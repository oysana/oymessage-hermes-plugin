"""Explicit browser ingress for the OyMessage namespace in hermes serve."""

import asyncio
import ipaddress
import json
import logging
import re
import time
from collections import OrderedDict
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response

from . import push
from .chat_link import Waiting
from .migration import LEGACY_ORIGINS, LEGACY_PROFILES
from .onboarding import suppress_first_contact_note
from .pairing import (
    DEVICE_RE, OTHER_DEVICE, RESERVED_PROFILES, SITE_ORIGINS, STORE_UNSAFE, TOKEN_RE, PairingStore, Refusal, StoreUnsafe,
    iso, settings_connect_link, strong_secret,
)
from .service import current_profile
from .updates import installed_version

logger = logging.getLogger(__name__)

PREFIX = "/api/plugins/oymessage"
WS_PATH = PREFIX + "/bridge"
EXCHANGE_PATH = PREFIX + "/pair/exchange"
MINT_PATH = PREFIX + "/pair/mint"
DOCTOR_PATH = PREFIX + "/doctor"
PUSH_PATH = PREFIX + "/push"
PANELS_PATH = PREFIX + "/panels"
MAX_EXCHANGE_BYTES = 4096
# A page tells its bridge socket whether it is in view; Hermes never sees this notification.
PRESENCE_METHOD = "oymessage.presence"
PROTOCOL = "oymessage.v1"
# Raised when the bridge starts to answer browsers differently, so setup restarts a serve that still runs older code.
WIRE = 3
PLUGIN_VERSION = installed_version(Path(__file__).parent)
# What a refused socket closes with. docs/HERMES-PLUGIN.md, "Wire contract", says what each one means to the page.
CLOSE_CODES = {401: 4401, 403: 4403, 410: 4408, 429: 4429}
BRIDGE_OFF = Refusal(403, "bridge-off")
NO_PROFILE = Refusal(403, "profile")
TOO_MANY_DIALS = Refusal(429, "too-many")
MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_FRAME_BYTES = 34 * 1024 * 1024  # 25 MiB of data plus base64 overhead
BROWSER_UPLOADS = {"file.attach", "image.attach_bytes", "pdf.attach"}
PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
METHODS = frozenset("""
client.capabilities profiles.list approval.pending approval.received approval.respond
session.list session.info session.create session.resume session.history session.activate session.status session.title
session.events.since session.close session.interrupt session.rename session.usage
session.context_breakdown session.compress session.branch session.branch_stored session.branch_whole
prompt.submit prompt.interrupt prompt.steer
gateway.ping cron.manage tools.list file.attach image.attach_bytes pdf.attach
""".split())


def valid_origin(origin):
    if not isinstance(origin, str):
        return False
    try:
        parts = urlsplit(origin)
        # Read the port to reject malformed authorities.
        parts.port
        return (
            bool(parts.hostname)
            and parts.username is None
            and parts.password is None
            and parts.geturl() == origin
            and not parts.path and not parts.query and not parts.fragment
            and (parts.scheme == "https" or parts.scheme == "http" and parts.hostname in LOOPBACK)
        )
    except ValueError:
        return False


class BridgeSettings:
    def __init__(self, origins, profiles, connect_url):
        self.origins = tuple(origins)
        self.profiles = frozenset(profiles)
        self.connect_url = connect_url
        parts = urlsplit(connect_url) if connect_url else None
        self.public_host = parts.hostname.lower() if parts and parts.scheme == "https" and parts.hostname else None


def valid_connect_url(url):
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
        parts.port
    except ValueError:
        return False
    if not valid_origin(url):
        return False
    return parts.scheme == "https" or parts.hostname in LOOPBACK


def opt_in_settings(config):
    """Validated bridge settings, or None when the bridge is off.

    A bridge enabled before profiles and origins were written explicitly keeps
    the lists it used to imply. That happens in memory only; the config file
    changes only through an explicit ``oymessage setup``.
    """
    options = config.get("oymessage") or {}
    options = options.get("bridge") if isinstance(options, dict) else None
    if not isinstance(options, dict) or options.get("enabled") is not True:
        return None
    origins = options.get("origins", list(LEGACY_ORIGINS))
    profiles = options.get("profiles", list(LEGACY_PROFILES))
    public_host = options.get("public_host")
    connect_url = options.get("connect_url")
    if connect_url is None and isinstance(public_host, str) and public_host:
        connect_url = "https://" + public_host
    if not isinstance(origins, list) or not origins or not all(map(valid_origin, origins)):
        raise ValueError("oymessage.bridge.origins must contain exact HTTPS or loopback HTTP origins")
    if not isinstance(profiles, list) or not profiles or any(
        not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile) or profile in RESERVED_PROFILES
        for profile in profiles
    ):
        raise ValueError("oymessage.bridge.profiles must contain existing Hermes profile names")
    if public_host is not None and (
        not isinstance(public_host, str) or not valid_origin("https://" + public_host)
        or urlsplit("https://" + public_host).port is not None
    ):
        raise ValueError("oymessage.bridge.public_host must be a hostname without scheme or port")
    if connect_url is not None and not valid_connect_url(connect_url):
        raise ValueError("oymessage.bridge.connect_url must be an exact HTTPS origin or loopback HTTP origin")
    if set(origins) & set(SITE_ORIGINS):
        origins = list(dict.fromkeys([*origins, *SITE_ORIGINS]))
    return BridgeSettings(origins, profiles, connect_url)


def resolved_profile_home(profile, resolve_profile_env):
    home = Path(resolve_profile_env(profile)).resolve()
    if profile != "default" and home.name != profile:
        raise ValueError("profile resolved outside its Hermes profiles directory")
    return home


def profile_on_request(scope, allowed, default_profile=None):
    values = parse_qs(scope["query_string"].decode("ascii"), keep_blank_values=True).get("profile", [])
    if not values and default_profile in allowed:
        return default_profile
    return values[0] if len(values) == 1 and values[0] in allowed else None


def rpc_profile(request, allowed, default_profile=None):
    """Resolve a request's profile and leave server-request replies untouched.

    Malformed requests are refused before any profile is chosen: params must
    be an object, and a given profile must be an allowed name.
    """
    if not isinstance(request, dict):
        return None
    method = request.get("method")
    if method is None:
        if isinstance(request.get("id"), str) and ("result" in request or "error" in request):
            return ""
        return None
    if not isinstance(method, str) or method not in METHODS:
        return None
    params = request.get("params", {})
    if not isinstance(params, dict):
        return None
    profile = params.get("profile")
    if profile is None:
        return default_profile if default_profile in allowed else None
    return profile if isinstance(profile, str) and profile in allowed else None


def browser_upload(params):
    # These Hermes RPCs may also read gateway-local files. Browser callers
    # have a byte upload, never a host path or a native staging reference.
    return params.get("path") is None and params.get("staged_upload") is None


def gateway_frame_allowed(frame, session_allowed):
    method = frame.get("method") if isinstance(frame, dict) else None
    if method == "event":
        payload = frame.get("params")
        if not isinstance(payload, dict):
            return False
        nested = payload.get("event")
        event = nested if isinstance(nested, dict) and isinstance(nested.get("type"), str) else payload
        if event.get("type") == "gateway.ready":
            return True
        if event.get("type") == "sessions.changed":
            return set(event) <= {"type"}
        session_id = event.get("session_id")
        return isinstance(session_id, str) and session_allowed(session_id)
    if method in {"approval", "secret", "sudo", "clarify"}:
        params = frame.get("params")
        session_id = params.get("session_id") if isinstance(params, dict) else None
        return isinstance(session_id, str) and session_allowed(session_id)
    return True


def enabled(config):
    plugins = config.get("plugins") or {}
    if not isinstance(plugins, dict):
        return False
    enabled_names = plugins.get("enabled")
    disabled_names = plugins.get("disabled")
    return (
        isinstance(enabled_names, list) and "oymessage" in enabled_names
        and (not isinstance(disabled_names, list) or "oymessage" not in disabled_names)
    )


def close_frame(refusal):
    return {"type": "websocket.close", "code": CLOSE_CODES[refusal], "reason": refusal.reason}


class RefusalBudget:
    """Attempts allowed: ``burst`` at once, then one per ``seconds``.

    A ticket and a key have 256 random bits, so this does not guard them; it
    keeps a flood of attempts from costing the host reads and writes.
    """

    def __init__(self, burst=20, seconds=3.0):
        self.burst, self.seconds = burst, seconds
        self.tokens, self.moment = float(burst), time.monotonic()

    def take(self):
        moment = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (moment - self.moment) / self.seconds)
        self.moment = moment
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class DialBudgets:
    """One budget of socket dials per address, good and bad alike.

    Five tabs that wake together dial about four times each (network back, page shown, window focused, first retry)
    and then slow down to one dial per 15 seconds each, so 60 at once and one more per second is far above them.
    """

    MAX_ADDRESSES = 1024

    def __init__(self, burst=60, seconds=1.0):
        self.burst, self.seconds = burst, seconds
        self.budgets = OrderedDict()

    def take(self, client):
        address = client[0] if client else ""
        try:
            parsed = ipaddress.ip_address(address)
            if parsed.version == 6 and parsed.ipv4_mapped is None:
                address = str(ipaddress.ip_network((parsed, 64), strict=False))  # One home or phone owns a whole /64.
        except ValueError:
            pass
        budget = self.budgets.setdefault(address, RefusalBudget(self.burst, self.seconds))
        self.budgets.move_to_end(address)
        if len(self.budgets) > self.MAX_ADDRESSES:
            self.budgets.popitem(last=False)
        return budget.take()


class BridgeIngress:
    oymessage_ingress = True

    def __init__(self, app, *, dashboard, endpoint, settings, launch_home, launch_profile):
        self.app = app
        self.dashboard = dashboard
        self.settings = settings
        self.profiles = settings.profiles
        self.public_host = settings.public_host
        self.origins = frozenset(settings.origins)
        self.refusals = RefusalBudget()
        self.dials = DialBudgets()
        self.mint_budgets = {}
        self.launch_home = launch_home.resolve()
        self.launch_profile = launch_profile
        self.pairing = PairingStore(launch_home)
        self.push = push.Hub(launch_home, self.pairing, self._profile_of) if push.AVAILABLE else None
        push.publish(self.push)
        self.cross_origin = self._cors()
        # A page asks for Home again and again; with the tag of the answer it holds, an unchanged Home costs no body.
        self.panels_cross_origin = self._cors(allow=["If-None-Match"], expose=["ETag"])
        self.endpoint = endpoint

    def _cors(self, allow=(), expose=()):
        return CORSMiddleware(
            self._authorize_http,
            allow_origins=self.origins,
            allow_methods=["GET", "PUT", "DELETE", "POST"],
            allow_headers=["Authorization", "Content-Type", *allow],
            expose_headers=expose,
            allow_private_network=True,
        )

    async def __call__(self, scope, receive, send):
        method = scope["type"]
        path = scope.get("path", "")
        if method not in {"http", "websocket"} or not path.startswith(PREFIX + "/"):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if method == "http" and "origin" not in headers and "device" not in parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True):
            # Existing dashboard-authenticated REST clients retain Hermes' route.
            await self.app(scope, receive, send)
            return
        if method == "websocket" and path != WS_PATH:
            await self.app(scope, receive, send)
            return
        same_origin = method == "http" and "origin" not in headers
        protocols = scope.get("subprotocols", [])
        foreign = not self._valid_host(headers) or (not same_origin and not self._valid_origin(headers))
        if method == "websocket" and (foreign or len(protocols) != 2 or protocols[0] != PROTOCOL):
            # No handshake: a page of another site cannot tell this from a computer that is off.
            await send({"type": "websocket.close", "code": 4403})
            return
        if foreign:
            await self._deny(scope, receive, send, 403)
            return
        if method == "http":
            await (self.panels_cross_origin if path == PANELS_PATH else self.cross_origin)(scope, receive, send)
        elif not self.dials.take(scope.get("client")):
            await self._deny(scope, receive, send, TOO_MANY_DIALS)
        else:
            await self._dispatch(scope, receive, send, protocols[1])

    def _valid_origin(self, headers):
        origins = headers.getlist("origin")
        return len(origins) == 1 and origins[0] in self.origins

    def _valid_host(self, headers):
        from hermes_cli.web_server_boundary import _is_accepted_host

        hosts = headers.getlist("host")
        state = self.dashboard.state
        bound_host = getattr(state, "bound_host", "")
        # The bridge is an explicit loopback service. A reverse proxy may send
        # its expected public hostname or the upstream loopback hostname.
        allowed_hosts = set(getattr(state, "trusted_public_hosts", ()))
        if self.public_host:
            allowed_hosts.add(self.public_host.lower())
        return len(hosts) == 1 and bound_host in LOOPBACK and _is_accepted_host(
            hosts[0], bound_host, frozenset(allowed_hosts),
        )

    def _profile_of(self, home):
        """The bridge profile whose Hermes home is ``home``, or None."""
        from hermes_cli.profiles import resolve_profile_env

        for name in sorted(self.profiles):
            try:
                if resolved_profile_home(name, resolve_profile_env) == home:
                    return name
            except (ValueError, FileNotFoundError, OSError):
                continue
        return None

    async def _push(self, scope, receive, grant, token):
        """``/push``: this browser's VAPID key and subscription. Only a device with its own pairing key subscribes."""
        if self.push is None or grant.kind != "session":
            return Response(status_code=404)
        method = scope["method"]
        if method == "GET":
            vapid = await asyncio.to_thread(self.push.store.vapid)
            subscribed = await asyncio.to_thread(self.push.store.subscribed, grant.device)
            return JSONResponse({"publicKey": vapid.public_key, "subscribed": subscribed}, headers={"Cache-Control": "no-store"})
        if method == "DELETE":
            await asyncio.to_thread(self.push.store.drop, {grant.device})
            return Response(status_code=204)
        if method != "PUT":
            return Response(status_code=405)
        body = b""
        while True:
            frame = await receive()
            if frame["type"] == "http.disconnect":
                return None
            body += frame.get("body", b"")
            if len(body) > MAX_EXCHANGE_BYTES:
                return JSONResponse({"detail": "Request body too large"}, status_code=413)
            if not frame.get("more_body"):
                break
        try:
            subscription = push.parse_subscription(json.loads(body))
        except (ValueError, TypeError):
            return JSONResponse({"detail": "Not a browser push subscription"}, status_code=400)
        # A browser revoked while it sent this does not get a subscription.
        if await asyncio.to_thread(self.pairing.status, token, grant.device):
            return Response(status_code=410)
        await asyncio.to_thread(self.push.store.subscribe, grant.device, subscription)
        return Response(status_code=204)

    def _mint_allowed(self, device):
        budget = self.mint_budgets.get(device)
        if budget is None:
            budget = self.mint_budgets[device] = RefusalBudget(burst=5, seconds=60.0)
        return budget.take()

    async def _mint(self, scope, receive, grant):
        """Mint a one-time phone ticket from a paired browser, never from the old shared code."""
        if scope["method"] != "POST":
            return Response(status_code=405)
        if grant.kind != "session" or grant.profiles is None:
            return JSONResponse({"detail": "This browser cannot create pairing links"}, status_code=403)
        if not self._mint_allowed(grant.device):
            return JSONResponse({"detail": "Too many pairing links. Wait a minute and try again."}, status_code=429)
        body = b""
        while True:
            frame = await receive()
            if frame["type"] == "http.disconnect":
                return None
            body += frame.get("body", b"")
            if len(body) > MAX_EXCHANGE_BYTES:
                return JSONResponse({"detail": "Request body too large"}, status_code=413)
            if not frame.get("more_body"):
                break
        try:
            payload = json.loads(body)
            profiles = payload.get("profiles") if isinstance(payload, dict) else None
        except ValueError:
            profiles = None
        requested = list(dict.fromkeys(profiles)) if isinstance(profiles, list) else []
        if not requested or any(not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile) or profile in RESERVED_PROFILES
                                for profile in requested):
            return JSONResponse({"detail": "Choose at least one valid profile"}, status_code=400)
        if not set(requested) <= grant.profiles or not set(requested) <= self.profiles:
            return JSONResponse({"detail": "A device can share only the profiles it already has"}, status_code=403)
        try:
            minted = await asyncio.to_thread(self.pairing.mint_ticket, grant, requested)
        except PermissionError:
            return JSONResponse({"detail": "This browser cannot create pairing links"}, status_code=403)
        return JSONResponse({
            **minted,
            "link": settings_connect_link(self.settings, minted["ticket"], profile=requested[0]),
        }, headers={"Cache-Control": "no-store"})

    def _scope(self, grant):
        """The profiles one credential may use, and the profile used when a request names none."""
        profiles = self.profiles if grant.profiles is None else self.profiles & grant.profiles
        return profiles, grant.default_profile or self.launch_profile

    async def _authorize_http(self, scope, receive, send):
        if scope["path"] == EXCHANGE_PATH:
            await self._exchange(scope, receive, send)
            return
        auth = Headers(scope=scope).getlist("authorization")
        token = auth[0][len("Bearer "):] if len(auth) == 1 and auth[0].startswith("Bearer ") else ""
        await self._dispatch(scope, receive, send, token)

    async def _deny(self, scope, receive, send, status):
        """Refuse a request, or a socket whose origin and host already passed: the page may know why."""
        if scope["type"] == "websocket":
            if status != 429:  # A flood must not fill the log either.
                logger.info("OyMessage bridge refused a browser: %s", status.reason)
            # Browsers only expose a close code after the handshake. Nothing is read in between.
            await receive()
            await send({"type": "websocket.accept", "subprotocol": PROTOCOL})
            await send(close_frame(status))
            return
        detail = {401: "Unauthorized", 403: "Bridge access denied", 410: "Device disconnected",
                  413: "Request body too large", 429: "Too many attempts. Wait a minute and open the link again."}[status]
        reason = {"reason": status.reason} if isinstance(status, Refusal) else {}
        await JSONResponse({"detail": detail, **reason}, status_code=int(status))(scope, receive, send)

    async def _exchange(self, scope, receive, send):
        """Trade a one-time link ticket for this browser's own device key, made of the secret it sends."""
        headers = Headers(scope=scope)
        if scope["method"] != "POST":
            await Response(status_code=405)(scope, receive, send)
            return
        # Only the configured website may exchange, never a same-origin or scripted request without Origin.
        if not self._valid_origin(headers):
            await self._deny(scope, receive, send, 403)
            return
        body = b""
        while True:
            frame = await receive()
            if frame["type"] == "http.disconnect":
                return
            body += frame.get("body", b"")
            if len(body) > MAX_EXCHANGE_BYTES:
                await self._deny(scope, receive, send, 413)
                return
            if not frame.get("more_body"):
                break
        try:
            payload = json.loads(body)
            ticket = payload.get("ticket")
        except (ValueError, AttributeError):
            payload, ticket = {}, None
        # A secret that is present but bad is refused before the ticket is touched, never replaced by the bridge's own.
        if "secret" in payload and not strong_secret(payload["secret"], ticket):
            await JSONResponse({"detail": "The secret must be 32 random bytes in base64url", "reason": "weak-secret"},
                               status_code=400)(scope, receive, send)
            return
        secret = payload.get("secret")
        from hermes_cli.config import read_user_config_raw

        # Only links that are not on file spend the budget, so a flood of wrong ones cannot lock out a real one.
        try:
            known = await asyncio.to_thread(self.pairing.has_ticket, ticket, secret)
        except StoreUnsafe:
            await self._deny(scope, receive, send, STORE_UNSAFE)
            return
        if not known and not self.refusals.take():
            await self._deny(scope, receive, send, 429)
            return
        if not isinstance(ticket, str) or not TOKEN_RE.fullmatch(ticket):
            response = JSONResponse({"detail": "Malformed pairing ticket"}, status_code=400)
        elif not enabled(read_user_config_raw(self.launch_home / "config.yaml")):
            await self._deny(scope, receive, send, BRIDGE_OFF)
            return
        else:
            result = await asyncio.to_thread(self.pairing.exchange, ticket, headers.get("user-agent", ""), self.profiles, secret,
                                             can_wait=payload.get("wait") is True)
            no_store = {"Cache-Control": "no-store"}
            if isinstance(result, Waiting):
                response = JSONResponse({"waiting": "chat", "number": result.number, "expires": iso(result.expires),
                                         "remainingMs": max(0, int((result.expires - time.time()) * 1000))},
                                        status_code=202, headers=no_store)
            elif isinstance(result, dict):
                response = JSONResponse(result, headers=no_store)
            else:
                reason = {"reason": result.reason} if isinstance(result, Refusal) else {}
                response = JSONResponse({"detail": "This link was already used or has expired. Ask Hermes for a new one.",
                                         **reason}, status_code=410, headers=no_store)
        await response(scope, receive, send)

    async def _dispatch(self, scope, receive, send, token):
        devices = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True).get("device")
        device_id = devices[0] if devices and len(devices) == 1 else None
        if device_id is None or not DEVICE_RE.fullmatch(device_id):
            await self._deny(scope, receive, send, OTHER_DEVICE)
            return
        try:
            grant = await asyncio.to_thread(self.pairing.authorize, token, device_id)
        except StoreUnsafe:
            grant = STORE_UNSAFE
        if isinstance(grant, int):
            await self._deny(scope, receive, send, grant)
            return

        from hermes_cli.config import read_user_config_raw
        from hermes_cli.profiles import resolve_profile_env
        from hermes_cli.web_server_profiles import _config_profile_scope

        if not enabled(read_user_config_raw(self.launch_home / "config.yaml")):
            await self._deny(scope, receive, send, BRIDGE_OFF)
            return
        if scope["type"] == "websocket":
            if not self._scope(grant)[0]:
                # The computer knows this browser, but the profile that serves now opens none of its profiles.
                await self._deny(scope, receive, send, NO_PROFILE)
                return
            status = await asyncio.to_thread(
                self.pairing.connect_device, token, device_id, Headers(scope=scope).get("user-agent", ""),
            )
            if status:
                await self._deny(scope, receive, send, status)
                return
            await self._socket(scope, receive, send, token, grant)
            return
        allowed, default_profile = self._scope(grant)
        try:
            # One resolved profile authorizes the request and scopes its dispatch below.
            profile = profile_on_request(scope, allowed, default_profile)
            home = resolved_profile_home(profile, resolve_profile_env) if profile else None
        except (ValueError, FileNotFoundError):
            home = None
        if home is None or not enabled(read_user_config_raw(home / "config.yaml")):
            await self._deny(scope, receive, send, NO_PROFILE)
            return
        path = scope["path"]
        if path == MINT_PATH:
            response = await self._mint(scope, receive, grant)
            if response is not None:
                await response(scope, receive, send)
            return
        if device_id and (path == PREFIX + "/devices" or path.startswith(PREFIX + "/devices/")):
            method = scope["method"]
            target = path.removeprefix(PREFIX + "/devices/")
            try:
                if path == PREFIX + "/devices" and method == "GET":
                    rows = await asyncio.to_thread(self.pairing.devices, grant)
                    response = JSONResponse({"devices": rows, "launchProfile": self.launch_profile})
                elif method == "DELETE" and DEVICE_RE.fullmatch(target):
                    await asyncio.to_thread(self.pairing.disconnect_device, grant, target)
                    response = Response(status_code=204)
                else:
                    response = Response(status_code=404)
            except PermissionError:
                response = Response(status_code=401)
            except KeyError:
                response = Response(status_code=404)
            await response(scope, receive, send)
            return
        if path == PUSH_PATH:
            response = await self._push(scope, receive, grant, token)
            if response is not None:
                await response(scope, receive, send)
            return
        if path == DOCTOR_PATH:
            # Only doctor's own key sees what this running bridge loaded, so setup can compare it to config.
            await (JSONResponse({
                "profiles": sorted(self.profiles), "origins": list(self.settings.origins),
                "connectUrl": self.settings.connect_url, "launchProfile": self.launch_profile, "wire": WIRE, "pluginVersion": PLUGIN_VERSION,
            }) if grant.kind == "probe" and scope["method"] == "GET" else Response(status_code=404))(scope, receive, send)
            return
        frames = []
        received = 0
        while True:
            frame = await receive()
            if frame["type"] == "http.disconnect":
                return
            received += len(frame.get("body", b""))
            if received > MAX_FRAME_BYTES:
                await self._deny(scope, receive, send, 413)
                return
            frames.append(frame)
            if not frame.get("more_body"):
                break
        # The upload may have taken a while: a browser revoked meanwhile is refused here.
        status = await asyncio.to_thread(self.pairing.status, token, device_id)
        if status:
            await self._deny(scope, receive, send, status)
            return
        buffered = iter(frames)

        async def read():
            frame = next(buffered, None)
            return await receive() if frame is None else frame

        with _config_profile_scope(profile):
            await self.endpoint(scope, read, send)

    async def _socket(self, scope, receive, send, token, grant):
        from gateway.session_authorities import owner_scope
        from hermes_cli.config import read_user_config_raw
        from hermes_cli.mcp_startup import start_deferred_mcp_discovery_now
        from hermes_cli.profiles import read_profile_meta, resolve_profile_env
        from tui_gateway import server
        from tui_gateway.contracts.registry import METHODS as CONTRACTS
        from tui_gateway.ws import handle_ws

        suppress_first_contact_note()
        allowed, default_profile = self._scope(grant)
        allowed_homes = set()
        for profile in allowed:
            try:
                home = resolved_profile_home(profile, resolve_profile_env)
                if enabled(read_user_config_raw(home / "config.yaml")):
                    allowed_homes.add(home)
            except (ValueError, FileNotFoundError, OSError):
                continue

        def live_session_allowed(session_id):
            session = server._sessions.get(session_id)
            if session is None:
                return False
            try:
                home = Path(session.get("profile_home") or self.launch_home).resolve()
            except (ValueError, OSError):
                return False
            return home in allowed_homes

        authority = getattr(self.dashboard.state, "session_authority", None)
        identity = {"user_id": "oymessage-owner", "provider": "oymessage-pairing"}
        if authority is not None:
            # Ingress validates the profile and all live session IDs per frame.
            identity.update(profile_scope="host", profile_id=authority.profile_id,
                            instance_id=authority.instance_id)
            scope["hermes.session_authority"] = authority

        delivered_requests = {}

        def authorize_rpc(request):
            profile = rpc_profile(request, allowed, default_profile)
            if profile is None:
                return False
            if profile == "":
                return False
            try:
                home = resolved_profile_home(profile, resolve_profile_env)
            except (ValueError, FileNotFoundError):
                return False
            if not enabled(read_user_config_raw(home / "config.yaml")):
                return False

            params = request.setdefault("params", {})
            method = request["method"]
            if method in BROWSER_UPLOADS and not browser_upload(params):
                return False
            for key in ("session_id", "parent_session_id"):
                session_id = params.get(key)
                session = server._sessions.get(session_id) if isinstance(session_id, str) else None
                if session is None:
                    # Legacy replay and approval fallback outlive the profile-bound runtime.
                    if key == "session_id" and method in {"session.events.since", "approval.respond"}:
                        return False
                    continue
                if Path(session.get("profile_home") or self.launch_home).resolve() != home:
                    return False
                if key == "session_id" and method == "approval.respond" and authority is None:
                    request_id = params.get("request_id")
                    if request_id:
                        from tools.approval import list_gateway_approvals

                        if not any(row.get("request_id") == request_id
                                   for row in list_gateway_approvals(session["session_key"])):
                            return False

            if method == "profiles.list":
                return True
            contract = CONTRACTS.get(method)
            if contract is None or "profile" not in contract.params.model_fields:
                # Connection metadata is validated here even when Hermes does
                # not put a profile argument on that RPC.
                if method not in {"gateway.ping", "client.capabilities", "tools.list", "approval.received"}:
                    return False
                if method == "tools.list" and home != self.launch_home:
                    # Hermes falls back to the launch profile when a session is gone by dispatch time,
                    # and the website never asks, so another profile does not get this method.
                    return False
                params.pop("profile", None)
            else:
                # Hermes dispatches in exactly the profile that was authorized.
                params["profile"] = profile
            return True

        def roster(include_sessions):
            profiles = []
            live = ()
            if include_sessions:
                from tools import async_delegation

                with server._sessions_lock:
                    live = tuple(server._sessions.items())
                has_delegation = getattr(async_delegation, "has_live_for_session", None)
            for name in sorted(allowed, key=lambda name: (name != self.launch_home.name, name)):
                try:
                    home = resolved_profile_home(name, resolve_profile_env)
                    config = read_user_config_raw(home / "config.yaml")
                    if not enabled(config):
                        continue
                    metadata = read_profile_meta(home)
                except (ValueError, OSError):
                    continue
                model = config.get("model")
                row = {
                    "name": name, "is_default": home == self.launch_home,
                    "display_name": metadata.get("display_name") or name,
                    "description": metadata.get("description") or "",
                    "model": model.get("default") if isinstance(model, dict) else model,
                }
                if include_sessions:
                    activity = []
                    for sid, session in live:
                        key = session.get("session_key")
                        session_home = session.get("profile_home") or self.launch_home
                        if (not key or Path(session_home).resolve() != home
                                or session.get("pending_hidden") or session.get("room_plumbing")):
                            continue
                        running = bool(session.get("running"))
                        delegated = bool(has_delegation and has_delegation(
                            origin_ui_session_id=sid, parent_session_id=key))
                        if running or delegated or server._open_requests(sid):
                            activity.append({
                                "id": key,
                                "runtime_id": sid,
                                "started_at": session.get("created_at"),
                                "updated_at": session.get("last_active"),
                                "running": running,
                                "has_subagents": delegated,
                            })
                    row["live_sessions"] = activity
                profiles.append(row)
            return {"profiles": profiles}

        async def reply(rpc_id, **fields):
            if await refused():
                return
            await send({"type": "websocket.send", "text": json.dumps({
                "jsonrpc": "2.0", "id": rpc_id, **fields,
            })})

        watch = self.pairing.watch(token, grant.device)
        connection = None
        revoked = False

        async def refused():
            """Close at once when this browser was revoked or expired, and drop Hermes's queued work."""
            nonlocal revoked
            status = watch.status()
            if status and not revoked:
                revoked = True
                await send(close_frame(status))
                # A plain disconnect lets Hermes finish every frame it already queued. A cancelled
                # connection drops them, as at server shutdown, and still runs its teardown.
                connection.cancel()
            return bool(status)

        async def send_gateway(message):
            if await refused():
                return
            if message["type"] == "websocket.send" and message.get("text"):
                frame = json.loads(message["text"])
                if not gateway_frame_allowed(frame, live_session_allowed):
                    return
                payload = frame.get("params") or {}
                if isinstance(payload, dict) and payload.get("type") == "request.cancel":
                    delivered_requests.pop(payload.get("payload", {}).get("id"), None)
                result = frame.get("result")
                replay = result.get("open_requests", []) if isinstance(result, dict) else []
                for outgoing in [frame, *(replay or [])]:
                    request_id = outgoing.get("id")
                    if isinstance(request_id, str) and isinstance(outgoing.get("method"), str):
                        if len(delivered_requests) >= 1024:
                            delivered_requests.pop(next(iter(delivered_requests)))
                        delivered_requests[request_id] = True
            await send(message)

        async def read():
            while True:
                frame = await receive()
                if frame["type"] != "websocket.receive":
                    return frame
                size = len(frame["text"].encode("utf-8")) if frame.get("text") is not None else 0
                if not size or size > MAX_UPLOAD_FRAME_BYTES:
                    await send({"type": "websocket.close", "code": 1009})
                    return {"type": "websocket.disconnect", "code": 1009}
                try:
                    request = json.loads(frame["text"])
                except (ValueError, RecursionError):
                    if size <= MAX_FRAME_BYTES:
                        return frame  # Hermes owns JSON-RPC parse errors.
                    request = None
                method = request.get("method") if isinstance(request, dict) else None
                if method == PRESENCE_METHOD:
                    params = request.get("params")
                    if view is not None and isinstance(params, dict) and isinstance(params.get("visible"), bool):
                        self.push.set_visible(grant.device, view, params["visible"])
                    if "id" in request:
                        await reply(request["id"], result={})
                    continue
                if size > MAX_FRAME_BYTES and (not isinstance(method, str) or method not in BROWSER_UPLOADS):
                    await send({"type": "websocket.close", "code": 1009})
                    return {"type": "websocket.disconnect", "code": 1009}
                if rpc_profile(request, allowed, default_profile) == "":
                    if delivered_requests.pop(request["id"], False):
                        if await refused():
                            return {"type": "websocket.disconnect", "code": 4408}
                        return frame
                    continue
                if await asyncio.to_thread(authorize_rpc, request):
                    # Rechecked after the profile checks, right before Hermes takes the frame.
                    if await refused():
                        return {"type": "websocket.disconnect", "code": 4408}
                    if request.get("method") == "profiles.list":
                        if "id" in request:
                            await reply(request["id"], result=await asyncio.to_thread(roster, request["params"].get("include_sessions") is True))
                        continue
                    frame["text"] = json.dumps(request)
                    return frame
                if isinstance(request, dict) and "id" in request:
                    await reply(request["id"], error={
                        "code": -32601, "message": "Method or profile unavailable on this bridge",
                    })

        async def watch_idle():
            # Between frames: a revoked browser's socket closes within a second even when nobody types.
            while not await refused():
                await asyncio.sleep(1)

        await asyncio.to_thread(start_deferred_mcp_discovery_now)
        view = self.push.attach(grant.device) if self.push is not None else None
        try:
            socket = WebSocket(scope, receive=read, send=send_gateway)
            with owner_scope(authority) if authority is not None else nullcontext():
                connection = asyncio.create_task(
                    handle_ws(socket, auth_identity=identity, operator=True, subprotocol=PROTOCOL))
                watcher = asyncio.create_task(watch_idle())
                try:
                    await connection
                except asyncio.CancelledError:
                    if not revoked or asyncio.current_task().cancelling():
                        raise
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
        finally:
            if view is not None:
                self.push.detach(grant.device, view)


def install_ingress(dashboard, router, config):
    # This hook is called only while Hermes mounts an explicitly enabled local
    # plugin. Its scoped ingress leaves every other Hermes route alone.
    if dashboard.middleware_stack is not None or any(
        getattr(entry.cls, "oymessage_ingress", False) for entry in dashboard.user_middleware
    ):
        return
    home, launch_profile = current_profile()
    settings = opt_in_settings(config)
    if settings is None:
        return
    endpoint = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    endpoint.include_router(router, prefix=PREFIX)
    dashboard.add_middleware(
        BridgeIngress, dashboard=dashboard, endpoint=endpoint, settings=settings,
        launch_home=home, launch_profile=launch_profile,
    )
