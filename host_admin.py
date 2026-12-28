"""Host-side setup and diagnostics for connecting OyMessage to Hermes.

``setup`` checks everything it can before it changes anything: the profile,
the plugin, the existing bridge config, who holds the port and whether the
route is public. Only then does it write the fields it needs and start
``hermes serve`` (as a user service where the platform has one). If the
running bridge then does not answer a browser with exactly those settings,
or setup is stopped (Ctrl+C, a crash), setup puts the previous config and
service back.
``doctor`` asks the bridge the same questions a browser does, starting
with a one-time link exchanged through the advertised address.
"""

import copy
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .bridge import (
    DOCTOR_PATH, EXCHANGE_PATH, LOOPBACK, PLUGIN_VERSION, PREFIX, PROFILE_NAME, PROTOCOL, WIRE, WS_PATH, enabled, opt_in_settings,
    resolved_profile_home, valid_connect_url,
)
from .migration import LEGACY_ORIGINS, LEGACY_PROFILES
from .pairing import APP_ORIGIN, RESERVED_PROFILES, LEGACY_SUNSET, PairingStore, StoreUnsafe, connect_link, hand_over
from .service import current_profile

DEFAULT_PORT = 9119
PLUGIN_SOURCE = "oysana/oymessage-hermes-plugin"
SERVICE_MARKER = "# Written by hermes oymessage setup"


class SetupError(Exception):
    pass


# Profile and config

def profile_home(profile):
    current_home, current = current_profile()
    if profile == current:
        return current_home.resolve()
    from hermes_cli.profiles import resolve_profile_env

    try:
        home = resolved_profile_home(profile, resolve_profile_env)
    except (ValueError, FileNotFoundError) as exc:
        raise SetupError(f"Hermes has no profile named {profile} ({exc})") from exc
    if not home.is_dir():
        raise SetupError(f"Hermes has no profile named {profile}")
    return home


def read_config(home):
    from hermes_cli.config import require_readable_config_before_write

    try:
        return require_readable_config_before_write(home / "config.yaml")
    except (OSError, ValueError) as exc:
        raise SetupError(f"{home / 'config.yaml'} cannot be read safely ({exc})") from exc


def write_config(home, config):
    from hermes_cli.config import atomic_config_write

    atomic_config_write(home / "config.yaml", config)


def config_bytes(home):
    try:
        return (home / "config.yaml").read_bytes()
    except FileNotFoundError:
        return None


def restore_config(home, before, written):
    """Put the exact file back. Hermes's own writer refuses to remove the keys setup added."""
    path = home / "config.yaml"
    if config_bytes(home) != written:
        print(f"{path} changed while setup ran, so it was left as it is now. Check oymessage.bridge there.")
        return
    if before is None:
        path.unlink(missing_ok=True)
        return
    handle, temporary = tempfile.mkstemp(dir=home, prefix=".config.")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(before)
        os.chmod(temporary, path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def chosen_profile(requested):
    profile = requested or current_profile()[1]
    if profile in RESERVED_PROFILES or not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile):
        raise SetupError(f"'{profile}' is not a Hermes profile name. Pass --profile NAME.")
    return profile


def plugin_installed(home, config):
    return (home / "plugins" / "oymessage" / "plugin.yaml").is_file() and enabled(config)


def install_hint(profile):
    return f"hermes -p {profile} plugins install {PLUGIN_SOURCE} --enable"


def planned_config(config, profile, connect_url, port, app_origin):
    """The config with only the bridge fields this setup needs. Raises SetupError if invalid."""
    options = config.get("oymessage", {})
    bridge = options.get("bridge", {}) if isinstance(options, dict) else None
    if not isinstance(options, dict) or not isinstance(bridge, dict):
        raise SetupError("oymessage.bridge in config.yaml is not a mapping; fix it by hand, setup will not overwrite it")
    was_enabled = bridge.get("enabled") is True
    new = copy.deepcopy(config)
    target = new.setdefault("oymessage", {}).setdefault("bridge", {})
    # An older enabled bridge implied these lists; writing them keeps its reach.
    profiles = list(bridge.get("profiles", LEGACY_PROFILES if was_enabled else []))
    origins = list(bridge.get("origins", LEGACY_ORIGINS if was_enabled else []))
    target["enabled"] = True
    target["profiles"] = profiles if profile in profiles else [*profiles, profile]
    # The default website is added only when no website is allowed yet; a named one is always added.
    if app_origin is None and not any(origin.startswith("https://") for origin in origins):
        app_origin = APP_ORIGIN
    target["origins"] = origins if app_origin is None or app_origin in origins else [*origins, app_origin]
    if connect_url is not None:
        target["connect_url"] = connect_url
    if port is not None:
        target["local_port"] = port
    try:
        opt_in_settings(new)
        connect_link(new, "x" * 43, profile=profile)
    except ValueError as exc:
        raise SetupError(f"the bridge config would be invalid: {exc}") from exc
    return new


def configured_url(config):
    """The address an existing config already gives browsers, enabled or not."""
    bridge = (config.get("oymessage") or {}).get("bridge") or {}
    if not isinstance(bridge, dict):
        return None
    url = bridge.get("connect_url")
    if url is None and isinstance(bridge.get("public_host"), str) and bridge["public_host"]:
        url = "https://" + bridge["public_host"]
    return url if valid_connect_url(url) else None


def configured_port(config):
    bridge = (config.get("oymessage") or {}).get("bridge") or {}
    port = bridge.get("local_port") if isinstance(bridge, dict) else None
    return port if isinstance(port, int) and 0 < port < 65536 else None


# Route

def tailscale_route(port):
    """The Tailscale HTTPS route to this loopback port, and whether it is public (Funnel)."""
    try:
        result = subprocess.run(
            ["tailscale", "serve", "status", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3, check=False,
        )
        status = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    web = status.get("Web") if isinstance(status, dict) else None
    funnel = status.get("AllowFunnel") if isinstance(status, dict) else None
    if not isinstance(web, dict):
        return None
    for hostport, entry in web.items():
        handlers = entry.get("Handlers") if isinstance(entry, dict) else None
        if not isinstance(handlers, dict):
            continue
        for path, handler in handlers.items():
            proxy = handler.get("Proxy") if isinstance(handler, dict) else None
            if not isinstance(proxy, str):
                continue
            target = urlsplit(proxy)
            if target.hostname not in {"127.0.0.1", "localhost", "::1"} or target.port != port:
                continue
            if path not in ("/", PREFIX, PREFIX + "/"):
                continue
            host = hostport.rstrip(".")
            if host.endswith(":443"):
                host = host[:-4]
            public = isinstance(funnel, dict) and bool(funnel.get(hostport))
            return "https://" + host.rstrip("."), public
    return None


@dataclass
class Route:
    url: str
    reason: str
    public: bool = False


def choose_route(port, explicit_url=None, public_host=None, existing_url=None):
    """The address browsers will use, and whether anyone on the internet may reach it.

    Only a this-computer address and a private Tailscale serve route count as
    private. A Funnel route, and any other address setup cannot check, count
    as public, wherever the address came from.
    """
    tailscale = tailscale_route(port)
    if explicit_url:
        if not valid_connect_url(explicit_url):
            raise SetupError("--connect-url must be an exact HTTPS origin or loopback HTTP origin")
        url, reason = explicit_url, "the address you gave"
    elif public_host:
        url = "https://" + public_host.strip().strip(".")
        if not valid_connect_url(url) or urlsplit(url).port is not None:
            raise SetupError("--public-host must be a hostname, without a scheme or port")
        reason = "the HTTPS host you gave"
    else:
        existing = urlsplit(existing_url) if existing_url else None
        if existing and existing.hostname in LOOPBACK and existing.port != port:
            existing_url = None  # A this-computer address follows the port; any other address is kept.
        if existing_url:
            url, reason = existing_url, "kept from your config"
        elif tailscale:
            url = tailscale[0]
            reason = "public Tailscale Funnel route" if tailscale[1] else "private Tailscale serve route (your tailnet only)"
        else:
            url, reason = f"http://127.0.0.1:{port}", "this computer only"
    if urlsplit(url).hostname in LOOPBACK:
        public = False
    elif tailscale and tailscale[0] == url:
        public = tailscale[1]
    else:
        public = True  # Not a route setup can see; treated as reachable from the internet.
    return Route(url, reason, public)


def this_computer_only(url):
    return urlsplit(url).hostname in LOOPBACK


THIS_COMPUTER_NOTE = ("this address works only in a browser on this computer, the one running Hermes. "
                      "For a phone or another computer, set up a Tailscale serve route, then run hermes oymessage setup again")


# Port owner and serve

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http(url, method="GET", headers=None, timeout=5, body=None):
    """(status, headers, parsed JSON) without following redirects, as the browser client does."""
    request = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
            raw = response.read(1024 * 1024)
            status, reply_headers = response.status, response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, {}
    except (OSError, ValueError) as exc:
        return None, {}, {"error": exc.__class__.__name__}
    try:
        return status, reply_headers, json.loads(raw or b"{}")
    except ValueError:
        return status, reply_headers, {}


def port_owner(port, home):
    """'ours', 'free', or a plain description of whoever else holds 127.0.0.1:port."""
    status, _headers, body = http(f"http://127.0.0.1:{port}/api/status", timeout=3)
    owner_home = body.get("hermes_home") if status == 200 and isinstance(body, dict) else None
    if isinstance(owner_home, str):
        try:
            if Path(owner_home).resolve() == home.resolve():
                return "ours"
        except OSError:
            pass
        return f"another Hermes backend ({owner_home})"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return "another program"
    except OSError:
        return "free"


def hermes_executable():
    sibling = Path(sys.executable).with_name("hermes")
    return str(sibling) if sibling.is_file() else shutil.which("hermes") or "hermes"


def serve_command(profile, port):
    return [hermes_executable(), "--profile", profile, "serve", "--isolated", "--skip-build",
            "--host", "127.0.0.1", "--port", str(port)]


def run(command, timeout=20):
    try:
        return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


class SystemdUser:
    """A systemd user unit, so serve comes back after a restart."""

    def __init__(self, profile):
        self.name = f"oymessage-hermes-{profile}.service"
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        self.path = base / "systemd" / "user" / self.name

    @staticmethod
    def available():
        if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
            return False
        result = run(["systemctl", "--user", "show-environment"], timeout=5)
        return bool(result and result.returncode == 0)

    def owned(self):
        return not self.path.exists() or self.path.read_text(errors="replace").startswith(SERVICE_MARKER)

    def install(self, command, home):
        unit = "\n".join([
            SERVICE_MARKER, "[Unit]", f"Description=Hermes serve for OyMessage ({home.name})", "",
            "[Service]", "ExecStart=" + " ".join(command), "Restart=on-failure", "RestartSec=5",
            "RestartPreventExitStatus=78", "", "[Install]", "WantedBy=default.target", "",
        ])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(unit)
        for step in (["daemon-reload"], ["enable", "--now", self.name]):
            result = run(["systemctl", "--user", *step])
            if not result or result.returncode != 0:
                raise SetupError(f"systemctl --user {' '.join(step)} failed: {(result.stderr if result else '').strip()}")
        linger = run(["loginctl", "show-user", os.environ.get("USER", ""), "--property=Linger"], timeout=5)
        if linger and "Linger=yes" in linger.stdout:
            return f"user service {self.name}: starts at boot"
        return (f"user service {self.name}: starts when you log in. To start it at boot before login, "
                "run: loginctl enable-linger")

    def restart(self):
        result = run(["systemctl", "--user", "restart", self.name])
        return bool(result and result.returncode == 0)

    def snapshot(self):
        return (self.path.read_bytes() if self.path.exists() else None), self.active()

    def restore(self, saved):
        content, was_active = saved
        if content is None:
            run(["systemctl", "--user", "disable", "--now", self.name])
            self.path.unlink(missing_ok=True)
            run(["systemctl", "--user", "daemon-reload"])
            return
        self.path.write_bytes(content)
        run(["systemctl", "--user", "daemon-reload"])
        run(["systemctl", "--user", "restart" if was_active else "stop", self.name])

    def active(self):
        result = run(["systemctl", "--user", "is-active", self.name], timeout=5)
        return bool(result and result.stdout.strip() == "active")


class LaunchAgent:
    """A launchd agent in the user's session, so serve comes back after a restart."""

    def __init__(self, profile):
        self.label = f"kz.oymessage.hermes.{profile}"
        self.path = Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @staticmethod
    def available():
        return sys.platform == "darwin" and bool(shutil.which("launchctl"))

    def owned(self):
        return not self.path.exists() or SERVICE_MARKER.lstrip("# ") in self.path.read_text(errors="replace")

    def install(self, command, home):
        import plistlib

        log = str(home / "oymessage" / "serve.log")
        (home / "oymessage").mkdir(parents=True, exist_ok=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(plistlib.dumps({
            "Label": self.label, "Comment": SERVICE_MARKER.lstrip("# "), "ProgramArguments": command,
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "StandardOutPath": log, "StandardErrorPath": log,
        }))
        domain = f"gui/{os.getuid()}"
        run(["launchctl", "bootout", f"{domain}/{self.label}"])
        result = run(["launchctl", "bootstrap", domain, str(self.path)])
        if not result or result.returncode != 0:
            raise SetupError(f"launchctl bootstrap failed: {(result.stderr if result else '').strip()}")
        return f"launch agent {self.label}: starts when you log in"

    def restart(self):
        result = run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{self.label}"])
        return bool(result and result.returncode == 0)

    def snapshot(self):
        return (self.path.read_bytes() if self.path.exists() else None), self.active()

    def restore(self, saved):
        content, was_active = saved
        domain = f"gui/{os.getuid()}"
        run(["launchctl", "bootout", f"{domain}/{self.label}"])
        if content is None:
            self.path.unlink(missing_ok=True)
            return
        self.path.write_bytes(content)
        if was_active:
            run(["launchctl", "bootstrap", domain, str(self.path)])

    def active(self):
        result = run(["launchctl", "print", f"gui/{os.getuid()}/{self.label}"], timeout=5)
        return bool(result and result.returncode == 0)


def user_service(profile):
    for kind in (SystemdUser, LaunchAgent):
        if kind.available():
            return kind(profile)
    return None


def start_detached(command, home):
    log_dir = home / "oymessage"
    log_dir.mkdir(parents=True, exist_ok=True)
    with open(log_dir / "serve.log", "ab", buffering=0) as log:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True, env=os.environ.copy())


def wait_for_serve(port, home, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if port_owner(port, home) == "ours":
            return True
        time.sleep(0.5)
    return False


# Browser-like checks

REPORTED = ("profiles", "origins", "connectUrl", "wire", "pluginVersion")


def loaded_settings(settings):
    """What the running bridge reports through the doctor route, for this config and this version of the plugin."""
    return {"profiles": sorted(settings.profiles), "origins": list(settings.origins), "connectUrl": settings.connect_url,
            "wire": WIRE, "pluginVersion": PLUGIN_VERSION}


@contextmanager
def exchanged_probe(base_url, origin, home, profile):
    """Exchange a one-time doctor ticket through base_url with a secret of our own, as the website does.

    Yields (key, device, None), or (None, None, the reason in plain words).
    The key and ticket are deleted on exit.
    """
    secret = secrets.token_urlsafe(32)
    with PairingStore(home).probe([profile]) as ticket:
        status, _headers, body = http(f"{base_url}{EXCHANGE_PATH}", "POST", {
            "Origin": origin, "Content-Type": "application/json", "User-Agent": "OyMessage doctor",
        }, body=json.dumps({"ticket": ticket, "secret": secret}).encode())
        if status == 200 and isinstance(body.get("device"), str):
            # A bridge that still runs the older plugin ignores the secret and answers with a key it made.
            yield body.get("key") or f"{body['device']}.{secret}", body["device"], None
        else:
            yield None, None, describe_http(status)


def doctor_get(base_url, origin, key, device, profile, method="GET"):
    query = urlencode({"device": device, "profile": profile})
    headers = {"Origin": origin, "Authorization": f"Bearer {key}"} if method == "GET" else {
        "Origin": origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization",
        "Access-Control-Request-Private-Network": "true"}
    return http(f"{base_url}{DOCTOR_PATH}?{query}", method, headers)


def running_settings(base_url, origin, home, profile):
    """The settings the bridge at base_url loaded, or None when a browser could not ask it."""
    with exchanged_probe(base_url, origin, home, profile) as (key, device, _reason):
        if key is None:
            return None
        status, _headers, body = doctor_get(base_url, origin, key, device, profile)
        return {name: body.get(name) for name in REPORTED} if status == 200 else None


def browser_checks(connect_url, origin, home, profile, expected=None):
    """Ask the bridge what a browser asks, through the address the link advertises.

    A doctor ticket is exchanged at connect_url like a website link. The key it
    buys checks the CORS preflight, REST with the settings the bridge loaded,
    and client.capabilities over the socket. It never appears in the device
    list and is deleted afterwards.
    """
    with exchanged_probe(connect_url, origin, home, profile) as (key, device, reason):
        rows = [("link exchange", key is not None, f"a one-time link works at {connect_url}" if key else reason)]
        if key is None:
            return rows
        status, headers, _ = doctor_get(connect_url, origin, key, device, profile, "OPTIONS")
        rows.append(("browser preflight", status == 200 and headers.get("access-control-allow-origin") == origin,
                     f"{origin} is allowed" if status == 200 else describe_http(status)))
        status, headers, body = doctor_get(connect_url, origin, key, device, profile)
        ok = status == 200 and headers.get("access-control-allow-origin") == origin
        loaded = {name: body.get(name) for name in REPORTED}
        if ok and expected is not None and loaded != expected:
            rows.append(("REST", False, "the running bridge has other settings than config.yaml, or an older plugin; "
                         "restart hermes serve"))
        else:
            rows.append(("REST", ok, "the bridge answers with these settings" if ok else describe_http(status)))
        rows.append(("chat WebSocket", *socket_check(connect_url, origin, key, device, profile)))
    return rows


def describe_http(status):
    if status is None:
        return "the bridge address could not be reached"
    if status == 404:
        return "Hermes answered, but the OyMessage bridge is not running there (restart hermes serve)"
    if status == 410:
        return "the running bridge does not know a link made just now: it still runs an older plugin; restart hermes serve"
    if status in (401, 403):
        return f"the bridge refused the request ({status}); check the website origin and route"
    return f"the bridge answered HTTP {status}"


def socket_check(connect_url, origin, key, device, profile, timeout=10):
    try:
        from websockets.sync.client import connect
    except ImportError:
        return False, "this Hermes has no websockets package to test the chat channel"
    parts = urlsplit(connect_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    url = f"{scheme}://{parts.netloc}{WS_PATH}?{urlencode({'device': device})}"
    try:
        with connect(url, origin=origin, subprotocols=[PROTOCOL, key], open_timeout=timeout, close_timeout=2) as ws:
            ws.send(json.dumps({"jsonrpc": "2.0", "id": "oy-doctor", "method": "client.capabilities",
                                "params": {"profile": profile}}))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                frame = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
                if frame.get("id") == "oy-doctor":
                    if "result" in frame:
                        return True, "connected and answered client.capabilities"
                    return False, f"client.capabilities failed: {frame.get('error', {}).get('message', 'error')}"
            return False, "connected, but client.capabilities did not answer"
    except Exception as exc:  # Any failure here is a finding, not a crash.
        return False, f"the chat channel could not open ({exc.__class__.__name__}: {str(exc)[:120]})"


# Commands

@dataclass
class Plan:
    profile: str
    home: Path
    config: dict
    new_config: dict
    port: int
    route: Route
    owner: str


def plan_setup(args):
    profile = chosen_profile(getattr(args, "profile", None))
    home = profile_home(profile)
    config = read_config(home)
    if not plugin_installed(home, config):
        raise SetupError(f"the OyMessage plugin is not installed and enabled in profile {profile}. Run: {install_hint(profile)}")
    try:
        opt_in_settings(config)
    except ValueError as exc:
        raise SetupError(f"the existing oymessage.bridge config is invalid ({exc}); fix it by hand") from exc
    try:
        PairingStore(home).known()
    except StoreUnsafe as exc:
        raise SetupError(str(exc)) from exc
    explicit_port = getattr(args, "port", None)
    port = explicit_port if explicit_port is not None else configured_port(config) or DEFAULT_PORT
    if not 0 < port < 65536:
        raise SetupError("--port must be between 1 and 65535")
    owner = port_owner(port, home)
    existing_url = configured_url(config)
    connect_url = getattr(args, "connect_url", None)
    public_host = getattr(args, "public_host", None)
    if owner not in ("ours", "free") and explicit_port is None and not (
        configured_port(config) or existing_url or connect_url or public_host
    ):
        try:
            with socket.socket() as candidate:
                candidate.bind(("127.0.0.1", 0))
                port = candidate.getsockname()[1]
        except OSError as exc:
            raise SetupError("no local port is available for OyMessage") from exc
        owner = port_owner(port, home)
        connect_url = f"http://127.0.0.1:{port}"
    if owner not in ("ours", "free"):
        raise SetupError(f"port {port} is used by {owner}. Setup will not touch it; pass --port with a free port")
    route = choose_route(port, connect_url, public_host, existing_url)
    if route.public and not getattr(args, "allow_public", False):
        what = "a public Tailscale Funnel route" if "Funnel" in route.reason else "not a this-computer or private Tailscale address"
        raise SetupError(f"{route.url} is {what}, so anyone on the internet may reach it. "
                         "Use a private route (tailscale serve without funnel), or pass --allow-public if you mean it")
    # Only what changes is written: the address when it is new, the port when given or missing.
    write_url = None if route.url == existing_url else route.url
    write_port = port if explicit_port or not configured_port(config) else None
    new_config = planned_config(config, profile, write_url, write_port, getattr(args, "app_origin", None))
    return Plan(profile, home, config, new_config, port, route, owner)


class Rollback:
    """What setup changed, so a failed setup can put it back."""

    def __init__(self, plan):
        self.plan = plan
        self.config_written = False
        self.before = self.written = None
        self.service = self.saved = self.process = None

    def run(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        try:
            if self.config_written:
                restore_config(self.plan.home, self.before, self.written)
        finally:
            if self.service is not None:
                self.service.restore(self.saved)  # A service that ran before restarts with the old config.


def ensure_serve(plan, settings, origin, rollback):
    """Start or reuse serve for the plan's profile. Returns (ready, plain-language note)."""
    service = user_service(plan.profile)
    if plan.owner == "ours":
        if running_settings(f"http://127.0.0.1:{plan.port}", origin, plan.home, plan.profile) == loaded_settings(settings):
            return True, f"already running on 127.0.0.1:{plan.port} with these settings"
        if service and service.path.exists() and service.owned() and service.active():
            rollback.service, rollback.saved = service, service.snapshot()
            if service.restart():
                return wait_for_serve(plan.port, plan.home), "restarted the OyMessage serve service to load the bridge settings"
        return False, (f"hermes serve for {plan.profile} is running with other settings and setup did not start it. "
                       "Stop that serve, then run hermes oymessage setup again")
    command = serve_command(plan.profile, plan.port)
    if service and service.owned():
        rollback.service, rollback.saved = service, service.snapshot()
        note = service.install(command, plan.home)
    else:
        rollback.process = start_detached(command, plan.home)
        note = ("started in the background. This system offers no user service, so it stops when the "
                "computer restarts; run hermes oymessage setup again after a restart")
    if not wait_for_serve(plan.port, plan.home):
        return False, f"hermes serve did not start; see {plan.home / 'oymessage' / 'serve.log'} or your service log"
    return True, note


def setup_command(args):
    try:
        plan = plan_setup(args)
    except SetupError as exc:
        print(f"Nothing was changed: {exc}.")
        return 1
    settings = opt_in_settings(plan.new_config)
    origin = next(origin for origin in settings.origins if origin.startswith("https://"))
    print("OyMessage setup")
    print(f"Profile: {plan.profile}")
    print(f"Route: {plan.route.url} ({plan.route.reason})")
    if plan.route.public:
        print("Warning: this route is public on the internet. Only paired browsers get in.")
    rollback = Rollback(plan)
    rows = []
    try:
        if plan.new_config != plan.config:
            rollback.before = config_bytes(plan.home)
            write_config(plan.home, plan.new_config)
            rollback.config_written, rollback.written = True, config_bytes(plan.home)
        ready, note = ensure_serve(plan, settings, origin, rollback)
        print(f"Serve: {note}")
        if ready:
            rows = browser_checks(settings.connect_url, origin, plan.home, plan.profile, loaded_settings(settings))
    except SetupError as exc:
        ready = False
        print(f"Serve: {exc}")
    except BaseException:  # Ctrl+C or a crash after the config write must not leave a half setup behind.
        rollback.run()
        print("Setup stopped before it finished. Your previous config and serve are back as they were.")
        raise
    for name, ok, message in rows:
        print(f"{name}: {'ready' if ok else 'not ready'} — {message}")
    if not ready or not rows or not all(ok for _, ok, _ in rows):
        rollback.run()
        print("No link was made because a browser could not connect. Your previous config and serve are back as they were.")
        print("Fix the first problem above, then run hermes oymessage setup again. To look closer: "
              f"hermes -p {plan.profile} oymessage doctor")
        return 2
    print()
    if this_computer_only(settings.connect_url):
        print(f"Note: {THIS_COMPUTER_NOTE}.")
    hand_over(connect_link(plan.new_config, PairingStore(plan.home).issue_ticket([plan.profile]), profile=plan.profile),
              plan.profile, show=getattr(args, "link", False))
    print(f"For another device later: hermes -p {plan.profile} oymessage pair")
    return 0


def configured_model(config):
    for section in ("agent", "model", "models"):
        value = config.get(section)
        if isinstance(value, dict):
            model = value.get("model") or value.get("default_model") or value.get("default")
            if isinstance(model, str) and model:
                return model
    value = config.get("model")
    return value if isinstance(value, str) and value else None


def doctor_command(args):
    home, profile = current_profile()
    rows = []
    try:
        config = read_config(home)
    except SetupError as exc:
        config = {}
        rows.append(("config", False, str(exc)))
    rows.append(("plugin", plugin_installed(home, config),
                 "installed and enabled" if plugin_installed(home, config) else f"missing; run {install_hint(profile)}"))
    try:
        settings = opt_in_settings(config)
    except ValueError as exc:
        settings = None
        rows.append(("bridge", False, f"config is invalid: {exc}"))
    else:
        bridge = (config.get("oymessage") or {}).get("bridge") or {}
        implied = settings is not None and not ("profiles" in bridge and "origins" in bridge)
        rows.append(("bridge", settings is not None,
                     "not enabled; run hermes oymessage setup" if settings is None else
                     f"profiles {', '.join(sorted(settings.profiles))}"
                     + (" (lists implied by an older install; setup writes them out)" if implied else "")))
    store = PairingStore(home)
    try:
        active, ended = store.known()
        rows.append(("browsers", True, f"{active} can connect, {ended} disconnected or expired; keys in {store.file}"
                     + ("" if active else ". Connect one: hermes oymessage pair")))
        usable = True
    except StoreUnsafe as exc:
        rows.append(("browsers", False, str(exc)))
        usable = False
    rows.extend(("older key store", False, f"not carried over: {reason}") for reason in store.skipped())
    port = configured_port(config) or DEFAULT_PORT
    owner = port_owner(port, home)
    rows.append(("serve", owner == "ours", {
        "ours": f"this profile's hermes serve answers on 127.0.0.1:{port}",
        "free": f"nothing answers on 127.0.0.1:{port}; run hermes oymessage setup",
    }.get(owner, f"127.0.0.1:{port} is held by {owner}")))
    if settings is not None and settings.connect_url:
        tailscale = tailscale_route(port)
        public = bool(tailscale and tailscale[0] == settings.connect_url and tailscale[1])
        rows.append(("route", True, settings.connect_url + (" (public Tailscale Funnel)" if public else "")
                     + (f"; {THIS_COMPUTER_NOTE}" if this_computer_only(settings.connect_url) else "")))
        if profile not in settings.profiles:
            rows.append(("profile", False, f"{profile} is not in oymessage.bridge.profiles; run hermes oymessage setup"))
        elif owner == "ours" and usable:
            origin = next((o for o in settings.origins if o.startswith("https://")), settings.origins[0])
            rows.extend(browser_checks(settings.connect_url, origin, home, profile, loaded_settings(settings)))
    elif settings is not None:
        rows.append(("route", False, "oymessage.bridge.connect_url is not set; run hermes oymessage setup"))
    try:
        from hermes_cli.version import get_version_info

        info = get_version_info()
        version = getattr(info, "version", None) or (info.get("version") if isinstance(info, dict) else None) or "unknown"
    except Exception:
        version = "unknown"
    rows.append(("version", True, f"Hermes {version}, OyMessage {PLUGIN_VERSION}"))
    model = configured_model(config if isinstance(config, dict) else {})
    rows.append(("model", bool(model), model or "no default model is visible in config.yaml"))
    legacy = store.legacy_browsers() if usable else []
    if legacy:
        rows.append(("old shared code", True, f"still accepted for {len(legacy)} registered browser(s) until "
                     f"{LEGACY_SUNSET.date().isoformat()}; devices --revoke with any of their IDs stops it for all of them, "
                     "browsers with their own key stay connected"))

    print("OyMessage doctor")
    failed = False
    for name, ok, message in rows:
        failed |= not ok
        print(f"{name}: {'ok' if ok else 'problem'} — {message}")
    print("No secrets or pairing links are shown.")
    return 1 if failed else 0


def add_admin_commands(commands):
    setup = commands.add_parser("setup", help="Connect this Hermes to the OyMessage website and print a one-time link")
    setup.add_argument("--profile", help="Hermes profile to connect (default: the profile Hermes is using)")
    setup.add_argument("--port", type=int, help=f"Loopback port for hermes serve (default: from config, else {DEFAULT_PORT})")
    setup.add_argument("--connect-url", help="Exact HTTPS (or loopback HTTP) address browsers use to reach this Hermes")
    setup.add_argument("--public-host", help="Existing HTTPS hostname for this computer")
    setup.add_argument("--app-origin", help=f"Website origin to allow (default: {APP_ORIGIN})")
    setup.add_argument("--allow-public", action="store_true", help="Allow a public Tailscale Funnel route")
    setup.add_argument("--link", action="store_true", help="Print the link and QR code instead of opening a browser here")
    setup.set_defaults(func=setup_command)
    from .updates import updates_command
    updates = commands.add_parser("updates", help="Show OyMessage update status")
    updates.add_argument("--follow", action="store_true", help="Allow Hermes to update this official release from main")
    updates.set_defaults(func=updates_command)
    doctor = commands.add_parser("doctor", help="Check the website connection the way a browser does")
    doctor.set_defaults(func=doctor_command)
