"""Browser pairing for the OyMessage ingress.

Pairing state v2 lives in the launch profile's ``oymessage/pairing.json`` and
holds SHA-256 digests only:

- ``tickets``: one-time link tickets, valid five minutes, each bound to the
  profiles it may open. Exchanging one consumes it under the store lock.
- ``sessions``: one per paired browser, bound to the same profiles, with a
  label, creation time, expiry and revocation flag. The browser keeps the
  only copy of its key.
- ``legacy``: the v1 shared code and its browser registry. It keeps the
  browsers already in that registry working until ``LEGACY_SUNSET``, until
  ``devices --revoke`` names any one of them, or until ``pair --rotate`` or
  ``pair --revoke``. The code admits no new browser. Every holder has the
  same code and could send another's ID, so the code ends for all of them
  at once; browsers with their own key stay.
"""

import argparse
import hashlib
import hmac
import re
import secrets
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

from .service import current_profile
from .store import JsonStore, Unchanged, now

DEVICE_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
KEY_RE = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.([A-Za-z0-9_-]{43})")
MAX_DEVICES = 256
TICKET_SECONDS = 5 * 60
SESSION_SECONDS = 180 * 24 * 3600
PROBE_SECONDS = 60
LEGACY_SUNSET = datetime(2027, 3, 1, tzinfo=timezone.utc)
RESERVED_PROFILES = frozenset({"current"})
# The OyMessage website: main deploys to APP_ORIGIN, and links point there. The old address serves the same app,
# so a bridge that allows either allows both (moving the main domain is the owner's decision).
APP_ORIGIN = "https://oymsg-next-iota.vercel.app"
SITE_ORIGINS = (APP_ORIGIN, "https://oymsg.vercel.app")


def clock():
    return time.time()


def digest(secret):
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Grant:
    """What one browser credential may reach.

    ``kind`` is "session", "probe" (doctor's own short-lived key) or
    "legacy". ``profiles`` is None for the legacy shared code, which reaches
    every bridge profile as it did in v1. ``expires`` is when it stops working.
    """

    kind: str
    device: str
    profiles: frozenset | None
    default_profile: str | None
    expires: float


def empty_state():
    return {"version": 2, "installationId": None, "tickets": {}, "sessions": {}, "legacy": None}


def normalize(state):
    """Read v1 or v2 state as v2. Plain-text fields are never carried over."""
    if state.get("version") == 2:
        state.pop("token", None)
        state.setdefault("installationId", None)
        state.setdefault("tickets", {})
        state.setdefault("sessions", {})
        state.setdefault("legacy", None)
        return state
    legacy = None
    if isinstance(state.get("sha256"), str):
        legacy = {"sha256": state["sha256"], "devices": state.get("devices") or {}}
    return {"rev": state.get("rev", 0), **empty_state(), "legacy": legacy}


class PairingStore(JsonStore):
    def __init__(self, home):
        super().__init__(home / "oymessage" / "pairing.json", empty_state)

    def _read(self):
        return normalize(super()._read())

    @staticmethod
    def _prune(state, moment):
        state["tickets"] = {key: row for key, row in state["tickets"].items() if row["expires"] > moment}
        state["sessions"] = {
            key: row for key, row in state["sessions"].items()
            if not (row.get("kind") == "probe" and row["expires"] <= moment)
        }

    # Host side

    @staticmethod
    def _ticket_row(profiles, moment, *, probe=False, added_by=None):
        row = {"profiles": list(profiles), "expires": moment + TICKET_SECONDS}
        if probe:
            row["probe"] = True
        if added_by:
            row["addedBy"] = added_by
        return row

    def issue_ticket(self, profiles, *, probe=False):
        if not profiles:
            raise ValueError("A ticket needs at least one profile")
        ticket = secrets.token_urlsafe(32)
        moment = clock()
        with self._write() as state:
            self._prune(state, moment)
            state["tickets"][digest(ticket)] = self._ticket_row(profiles, moment, probe=probe)
        return ticket

    def mint_ticket(self, grant, profiles):
        """A paired browser's one-time ticket for a subset of its own profiles."""
        requested = list(dict.fromkeys(profiles))
        if grant.kind != "session" or grant.profiles is None or not requested or not set(requested) <= grant.profiles:
            raise PermissionError
        ticket = secrets.token_urlsafe(32)
        moment = clock()
        with self._write() as state:
            if self.authorize_grant(state, grant) is not None:
                raise PermissionError
            self._prune(state, moment)
            state["tickets"][digest(ticket)] = self._ticket_row(requested, moment, added_by=grant.device)
        return {"ticket": ticket, "profiles": requested, "expires": iso(moment + TICKET_SECONDS)}

    def sessions(self):
        moment = clock()
        state = self._read()
        rows = []
        for row in state["sessions"].values():
            if row.get("kind") == "probe":
                continue
            status = "revoked" if row.get("revoked") else "expired" if row["expires"] <= moment else "active"
            item = {**{key: value for key, value in row.items() if key != "sha256"}, "status": status}
            parent = state["sessions"].get(row.get("addedBy", ""))
            if parent:
                item["addedByLabel"] = parent["label"]
            rows.append(item)
        return sorted(rows, key=lambda row: row["created"])

    def legacy_browsers(self):
        """Browsers the old shared code still admits, or [] once it no longer works."""
        legacy = self._read()["legacy"]
        if not legacy or clock() >= LEGACY_SUNSET.timestamp():
            return []
        return [row for row in legacy["devices"].values() if not row.get("revoked")]

    def revoke_session(self, target):
        """Revoke a browser by its ID or a unique prefix of at least four characters.

        Naming an old shared-code browser ends the shared code: ``ended`` counts the browsers it still admitted.
        """
        with self._write() as state:
            legacy = (state["legacy"] or {}).get("devices", {})
            candidates = [
                row for key, row in [*state["sessions"].items(), *legacy.items()]
                if row.get("kind") != "probe" and not row.get("revoked") and len(target) >= 4 and key.startswith(target)
            ]
            if len(candidates) != 1:
                raise KeyError(target)
            row = candidates[0]
            if "deviceId" in row:
                ended = sum(not other.get("revoked") for other in legacy.values())
                for other in legacy.values():
                    other["revoked"] = True
                return {"id": row["deviceId"], "label": row["label"], "legacy": True, "ended": ended}
            revoked = self._revoke_with_descendants(state, row["id"])
            result = {"id": row["id"], "label": row["label"], "legacy": False, "ended": 0}
        self._forget_push(set(revoked))
        return result

    @staticmethod
    def _revoke_with_descendants(state, root):
        """Revoke a session and every generation minted from it. Returns all ids."""
        pending = {root}
        revoked = set()
        while pending:
            current = pending.pop()
            if current in revoked:
                continue
            row = state["sessions"].get(current)
            if row is None:
                continue
            row["revoked"] = True
            revoked.add(current)
            pending.update(key for key, child in state["sessions"].items() if child.get("addedBy") == current)
        return revoked

    def revoke_all(self):
        """Stop every browser: the legacy code, unused tickets and all sessions."""
        with self._write() as state:
            state["legacy"] = None
            state["tickets"] = {}
            for row in state["sessions"].values():
                row["revoked"] = True
        self._forget_push(None)

    def _forget_push(self, devices):
        """An unpaired browser's push subscription goes with it (None: every browser's)."""
        from .push import PushStore

        PushStore(self.file.parent.parent).drop(devices)

    @contextmanager
    def probe(self, profiles):
        """A one-time ticket for doctor, exchanged like a browser's link.

        The key it buys lasts a minute, is never listed, and is deleted with
        the ticket afterwards.
        """
        ticket = self.issue_ticket(profiles, probe=True)
        try:
            yield ticket
        finally:
            key = digest(ticket)
            with self._write() as state:
                state["tickets"].pop(key, None)
                state["sessions"] = {
                    sid: row for sid, row in state["sessions"].items() if row.get("ticket") != key
                }

    # Browser side

    def has_ticket(self, ticket):
        return isinstance(ticket, str) and bool(TOKEN_RE.fullmatch(ticket)) and digest(ticket) in self._read()["tickets"]

    def exchange(self, ticket, user_agent, allowed_profiles):
        """Consume a ticket and create one device session. Returns None when refused.

        A ticket that is not on file is refused from a plain read: no lock, no write.
        """
        if not isinstance(ticket, str) or not TOKEN_RE.fullmatch(ticket):
            return None
        key = digest(ticket)
        if key not in self._read()["tickets"]:
            return None
        session_id = str(uuid.uuid4())
        secret = secrets.token_urlsafe(32)
        moment = clock()
        paired = None
        with self._write() as state:
            entry = state["tickets"].pop(key, None)
            if entry is None:
                raise Unchanged  # Another request used it between the read and the lock.
            self._prune(state, moment)
            if entry["expires"] <= moment or not set(entry["profiles"]) <= set(allowed_profiles):
                return None  # The ticket is removed either way, so a refused ticket is not retried.
            active = [row for row in state["sessions"].values() if not row.get("revoked") and row["expires"] > moment]
            if len(active) >= MAX_DEVICES:
                return None
            seconds = PROBE_SECONDS if entry.get("probe") else SESSION_SECONDS
            row = {
                "id": session_id, "sha256": digest(secret), "profiles": entry["profiles"],
                "label": device_label(user_agent), "created": iso(moment), "lastSeen": iso(moment),
                "expires": moment + seconds, "revoked": False,
            }
            if entry.get("addedBy"):
                row["addedBy"] = entry["addedBy"]
            if entry.get("probe"):
                row.update(kind="probe", label="doctor", ticket=key)
            if not state.get("installationId"):
                state["installationId"] = str(uuid.uuid4())
            state["sessions"][session_id] = row
            paired = {
                "key": f"{session_id}.{secret}", "device": session_id, "installationId": state["installationId"], "profile": entry["profiles"][0],
                "profiles": entry["profiles"], "expires": iso(moment + seconds),
            }
        return paired

    def authorize(self, credential, device_id, state=None):
        """Return the Grant for a browser credential, or an HTTP status."""
        state = state or self._read()
        if not isinstance(credential, str):
            return 401
        match = KEY_RE.fullmatch(credential)
        if match:
            session = state["sessions"].get(match.group(1))
            if session is None or not hmac.compare_digest(digest(match.group(2)), session["sha256"]):
                return 401
            if device_id != session["id"]:
                return 403
            if session.get("revoked") or session["expires"] <= clock():
                return 410
            kind = "probe" if session.get("kind") == "probe" else "session"
            return Grant(kind, session["id"], frozenset(session["profiles"]), session["profiles"][0], session["expires"])
        legacy = state["legacy"]
        if (
            not TOKEN_RE.fullmatch(credential) or not legacy or clock() >= LEGACY_SUNSET.timestamp()
            or not hmac.compare_digest(digest(credential), legacy["sha256"])
        ):
            return 401
        # Only browsers already registered under v1 keep the shared code; a new or revoked ID is refused.
        row = legacy["devices"].get(device_id)
        if row is None or row.get("revoked"):
            return 410
        return Grant("legacy", device_id, None, None, LEGACY_SUNSET.timestamp())

    def status(self, credential, device_id):
        grant = self.authorize(credential, device_id)
        return grant if isinstance(grant, int) else None

    def watch(self, credential, device_id):
        return Watch(self, credential, device_id)

    def connect_device(self, credential, device_id, user_agent):
        """Record a browser's socket connection. Returns an HTTP status on refusal."""
        with self._write() as state:
            grant = self.authorize(credential, device_id, state)
            if isinstance(grant, int) or grant.kind == "probe":
                raise Unchanged
            if grant.kind == "session":
                state["sessions"][device_id]["lastSeen"] = now()
            else:
                state["legacy"]["devices"][device_id].update(label=device_label(user_agent), lastSeen=now())
        return grant if isinstance(grant, int) else None

    def devices(self, grant):
        state = self._read()
        if grant.kind == "legacy":
            # Everyone on the old code holds the same secret: showing the other IDs would let a revoked
            # browser borrow one. The host lists them all.
            row = state["legacy"]["devices"].get(grant.device)
            return [row] if row and not row.get("revoked") else []
        moment = clock()
        rows = []
        for row in state["sessions"].values():
            if (row.get("kind") == "probe" or row.get("revoked") or row["expires"] <= moment
                    or not set(row["profiles"]) & grant.profiles):
                continue
            item = {"deviceId": row["id"], "label": row["label"], "firstSeen": row["created"],
                    "lastSeen": row.get("lastSeen") or row["created"], "profile": row["profiles"][0], "expires": iso(row["expires"])}
            parent = state["sessions"].get(row.get("addedBy", ""))
            if parent:
                item["addedBy"] = {"deviceId": parent["id"], "label": parent["label"]}
            rows.append(item)
        return rows

    def disconnect_device(self, grant, target):
        with self._write() as state:
            if isinstance(self.authorize_grant(state, grant), int):
                raise PermissionError
            if grant.kind == "legacy":
                devices = state["legacy"]["devices"]
                if target != grant.device or target not in devices:
                    raise KeyError(target)
                devices[target]["revoked"] = True
                return
            row = state["sessions"].get(target)
            if row is None or row.get("kind") == "probe" or not set(row["profiles"]) & grant.profiles:
                raise KeyError(target)
            revoked = self._revoke_with_descendants(state, target)
        self._forget_push(set(revoked))

    @staticmethod
    def authorize_grant(state, grant):
        """Recheck a grant inside a write, so a revoked caller cannot act."""
        if grant.kind == "legacy":
            legacy = state["legacy"]
            if not legacy or legacy["devices"].get(grant.device, {}).get("revoked"):
                return 410
            return None
        row = state["sessions"].get(grant.device)
        if row is None or row.get("revoked") or row["expires"] <= clock():
            return 410
        return None


class Watch:
    """One browser credential, rechecked before every frame.

    Cheap enough for that: a stat of pairing.json, a full recheck only after
    the file changed, and the key's own expiry. A refusal is final.
    """

    def __init__(self, store, credential, device_id):
        self.store, self.credential, self.device_id = store, credential, device_id
        self.stamp, self.expires, self.refused, self.authorized = object(), None, None, False

    def status(self):
        if self.refused is None:
            stamp = self.store.stamp()
            if stamp != self.stamp:
                self.stamp = stamp
                grant = self.store.authorize(self.credential, self.device_id)
                if isinstance(grant, int):
                    self.refused = 410 if self.authorized and grant == 401 else grant
                else:
                    self.authorized = True
                    self.expires = grant.expires
            if self.refused is None and clock() >= self.expires:
                self.refused = 410
        return self.refused


def device_label(user_agent):
    browser = next((name for marker, name in (
        ("Edg", "Edge"), ("OPR", "Opera"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"),
        ("Chrome", "Chrome"), ("CriOS", "Chrome"), ("Safari", "Safari"),
    ) if marker in user_agent), "Browser")
    platform = next((name for marker, name in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
        ("Windows", "Windows"), ("Macintosh", "macOS"), ("Linux", "Linux"),
    ) if marker in user_agent), "")
    return f"{browser} · {platform}" if platform else browser


def settings_connect_link(settings, ticket, *, profile):
    if not settings.connect_url:
        raise ValueError("Set oymessage.bridge.connect_url before printing a connect link")
    app_origin = APP_ORIGIN if APP_ORIGIN in settings.origins else next(
        (origin for origin in settings.origins if origin.startswith("https://")), None)
    if app_origin is None:
        raise ValueError("Add the exact HTTPS origin of the OyMessage website to oymessage.bridge.origins")
    parts = urlsplit(app_origin)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.path or parts.query or parts.fragment:
        raise ValueError("The OyMessage app origin must be an exact HTTPS origin")
    if profile not in settings.profiles:
        raise ValueError(f"Profile {profile} is not allowed in oymessage.bridge.profiles")
    return f"{app_origin}/connect#{urlencode({'url': settings.connect_url, 'ticket': ticket, 'profile': profile})}"


def connect_link(config, ticket, *, profile):
    from .bridge import opt_in_settings

    settings = opt_in_settings(config)
    if settings is None:
        raise ValueError("Enable oymessage.bridge before printing a connect link")
    return settings_connect_link(settings, ticket, profile=profile)


def terminal_qr(text):
    """A terminal QR code from the qrcode package Hermes ships, or '' when unavailable."""
    try:
        import io

        import qrcode

        code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=1, border=1)
        code.add_data(text)
        code.make(fit=True)
        out = io.StringIO()
        code.print_ascii(out=out, invert=True)
        return out.getvalue()
    except Exception:  # A QR code is a convenience; the link above it always works.
        return ""


def print_link(link):
    print("Open this one-time link on the device you want to connect (valid 5 minutes, works once):")
    print(link)
    qr = terminal_qr(link)
    if qr:
        print()
        print(qr)
    else:
        print("(No QR code: this Hermes has no qrcode package. The link works the same.)")


def configure_cli(parser):
    commands = parser.add_subparsers(dest="oymessage_command", required=True)
    from .host_admin import add_admin_commands

    add_admin_commands(commands)
    pair = commands.add_parser("pair", help="Print a one-time link that connects one browser")
    action = pair.add_mutually_exclusive_group()
    action.add_argument("--rotate", action="store_true", help="Disconnect every browser, then print a new link")
    action.add_argument("--revoke", action="store_true", help="Disconnect every browser and cancel unused links")
    pair.add_argument("--link", action="store_true", help=argparse.SUPPRESS)
    # Not --profile: Hermes takes the first -p/--profile anywhere on the line as its own profile switch.
    pair.add_argument("--open", action="append", metavar="PROFILE",
                      help="Profile the browser may open (repeat for more; default: this profile)")
    pair.set_defaults(func=pair_command)
    devices = commands.add_parser("devices", help="List connected browsers or disconnect one")
    devices.add_argument("--revoke", metavar="DEVICE_ID", help="Disconnect one browser by its ID (or a unique prefix). "
                         "An old shared-code ID ends that code for every old-code browser")
    devices.set_defaults(func=devices_command)


def ticket_profiles(requested, current, settings):
    profiles = list(dict.fromkeys(requested or [current]))
    for name in profiles:
        if name in RESERVED_PROFILES:
            raise ValueError(f"'{name}' is not a profile name. Name the profile explicitly.")
        if name not in settings.profiles:
            raise ValueError(f"Profile {name} is not allowed in oymessage.bridge.profiles")
    return profiles


def pair_command(args):
    from .bridge import opt_in_settings

    home, profile = current_profile()
    store = PairingStore(home)
    if args.revoke:
        store.revoke_all()
        print("Every OyMessage browser is disconnected and unused links are cancelled.")
        return 0
    try:
        from hermes_cli.config import read_user_config_raw

        config = read_user_config_raw(home / "config.yaml")
        settings = opt_in_settings(config)
        if settings is None:
            raise ValueError("Enable oymessage.bridge first: run hermes oymessage setup")
        profiles = ticket_profiles(getattr(args, "open", None), profile, settings)
        connect_link(config, "x" * 43, profile=profiles[0])
    except ValueError as exc:
        print(str(exc))
        return 1
    if args.rotate:
        store.revoke_all()
        print("Every previously connected browser is disconnected.")
    print_link(connect_link(config, store.issue_ticket(profiles), profile=profiles[0]))
    return 0


def devices_command(args):
    home, _profile = current_profile()
    store = PairingStore(home)
    if args.revoke:
        try:
            row = store.revoke_session(args.revoke)
        except KeyError:
            print(f"No single browser matches {args.revoke}. Run hermes oymessage devices to see the IDs.")
            return 1
        if row["legacy"]:
            print(f"{row['label']} ({row['id']}) used the old shared code. Every browser on that code holds the same "
                  f"secret and could send another's ID, so the code itself is now off: {row['ended']} old-code "
                  "browser(s) are disconnected and their open chats close within a few seconds. Browsers paired with "
                  "their own key stay connected. Connect an old browser again with: hermes oymessage pair")
        else:
            print(f"Disconnected {row['label']} ({row['id']}). Its open chat closes within a few seconds.")
        return 0
    rows = [row for row in store.sessions() if row["status"] != "revoked"]
    legacy = store.legacy_browsers()
    if not rows and not legacy:
        print("No browsers are connected.")
    for row in rows:
        seen = row.get("lastSeen") or row["created"]
        added = f"  added by {row['addedByLabel']}" if row.get("addedByLabel") else ""
        print(f"{row['id']}  {row['label']}  profile {', '.join(row['profiles'])}  "
              f"last seen {seen[:16].replace('T', ' ')}  {row['status']} until {iso(row['expires'])[:10]}{added}")
    for row in legacy:
        print(f"{row['deviceId']}  {row['label']}  old shared code, every bridge profile  "
              f"last seen {(row.get('lastSeen') or '')[:16].replace('T', ' ')}")
    if legacy:
        print(f"The old shared code works only for the {len(legacy)} browser(s) above, until "
              f"{LEGACY_SUNSET.date().isoformat()}. devices --revoke with any of their IDs stops it for all of them; "
              "browsers with their own key stay connected.")
    return 0
