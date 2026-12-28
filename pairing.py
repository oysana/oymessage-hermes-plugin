"""Browser pairing for the OyMessage ingress.

One computer has one key store: ``oymessage/pairing.json`` in the root Hermes
folder, whichever profile serves or runs a command. It holds SHA-256 digests
only:

- ``tickets``: one-time link tickets, valid five minutes, each bound to the
  profiles it may open. Exchanging one consumes it under the store lock.
- ``sessions``: one per paired browser, bound to the same profiles, with a
  label, creation time, expiry and revocation flag. The browser keeps the
  only copy of its key, and makes the secret half itself.
- ``chat``: the one link given in a chat, see ``chat_link``.
- ``carried``: which per-profile stores of older plugins were merged in, and
  at which revision.
- ``legacy``: the v1 shared code and its browser registry. It keeps the
  browsers already in that registry working until ``LEGACY_SUNSET``, until
  ``devices --revoke`` names any one of them, or until ``pair --rotate`` or
  ``pair --revoke``. The code admits no new browser. Every holder has the
  same code and could send another's ID, so the code ends for all of them
  at once; browsers with their own key stay.
"""

import argparse
import base64
import grp
import hashlib
import hmac
import logging
import os
import pwd
import re
import secrets
import sys
import time
import uuid
import webbrowser
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from . import chat_link
from .service import current_profile
from .store import JsonStore, Unchanged, now

logger = logging.getLogger(__name__)

DEVICE_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
KEY_RE = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.([A-Za-z0-9_-]{43})")
MAX_DEVICES = 256
TICKET_SECONDS = 5 * 60
SESSION_SECONDS = 180 * 24 * 3600
PROBE_SECONDS = 60
# How long a browser may repeat its own exchange, because the first answer can get lost on the way.
REPEAT_SECONDS = 60
# 32 random bytes hold about 30 different values. Fewer than 16 means the secret was not random.
SECRET_VARIETY = 16
LEGACY_SUNSET = datetime(2027, 3, 1, tzinfo=timezone.utc)
RESERVED_PROFILES = frozenset({"current"})
TEXT_BROWSERS = frozenset({"www-browser", "links", "elinks", "lynx", "w3m", "browsh"})
# The OyMessage website: main deploys to APP_ORIGIN, and links point there. The old address serves the same app,
# so a bridge that allows either allows both (moving the main domain is the owner's decision).
APP_ORIGIN = "https://oymsg.vercel.app"
SITE_ORIGINS = (APP_ORIGIN, "https://oymsg-next-iota.vercel.app")


def clock():
    return time.time()


def digest(secret):
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Refusal(int):
    """An HTTP status plus the one word that tells the page which case it is."""

    def __new__(cls, status, reason):
        refusal = super().__new__(cls, status)
        refusal.reason = reason
        return refusal


UNKNOWN = Refusal(401, "unknown")
OTHER_DEVICE = Refusal(403, "device")
STORE_UNSAFE = Refusal(403, "key-store")
DISCONNECTED = Refusal(410, "disconnected")
EXPIRED = Refusal(410, "expired")


class StoreUnsafe(Exception):
    """The key store cannot be trusted or read. The text says which file and what to do."""


def strong_secret(secret, ticket):
    """True for 32 random bytes in base64url (43 characters) that are not the ticket from the link."""
    if not isinstance(secret, str) or not TOKEN_RE.fullmatch(secret) or secret == ticket:
        return False
    raw = base64.urlsafe_b64decode(secret + "=")
    return len(set(raw)) >= SECRET_VARIETY and base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") == secret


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
    return {"version": 2, "installationId": None, "tickets": {}, "sessions": {}, "legacy": None, "carried": {}, "chat": None}


def normalize(state):
    """Read v1 or v2 state as v2. Plain-text fields are never carried over."""
    if state.get("version") == 2:
        state.pop("token", None)
        state.setdefault("installationId", None)
        state.setdefault("tickets", {})
        state.setdefault("sessions", {})
        state.setdefault("legacy", None)
        state.setdefault("carried", {})
        state.setdefault("chat", None)
        return state
    legacy = None
    if isinstance(state.get("sha256"), str):
        legacy = {"sha256": state["sha256"], "devices": state.get("devices") or {}}
    return {"rev": state.get("rev", 0), **empty_state(), "legacy": legacy}


def computer_root(home):
    """The root Hermes folder of the computer that holds this profile's home."""
    home = Path(home)
    if home.parent.name == "profiles":
        return home.parent.parent
    with suppress(ImportError, OSError):
        from hermes_constants import get_default_hermes_root

        root = get_default_hermes_root()
        # A profile folder may be a link to another disk, and callers may hold the resolved path.
        if any(entry.resolve() == home.resolve() for entry in (root / "profiles").iterdir()):
            return root
    return home


def writable_by_others(info):
    """True when another user of this computer could have written the file.

    A group-writable file is fine while the group is the user's own private one, which is how a copy or a restore
    leaves it on most Linux systems (umask 002).
    """
    uid = os.geteuid()
    if info.st_mode & 0o002 or (uid and info.st_uid not in (0, uid)):
        return True
    if not info.st_mode & 0o020:
        return False
    try:
        me, group = pwd.getpwuid(uid), grp.getgrgid(info.st_gid)
    except KeyError:
        return True
    return info.st_gid != me.pw_gid or group.gr_name != me.pw_name or bool(set(group.gr_mem) - {me.pw_name})


class KeyFile(JsonStore):
    """One pairing.json. A file somebody else could have written is refused, never used and never overwritten."""

    def __init__(self, path):
        super().__init__(path, empty_state)

    def _read(self):
        try:
            with suppress(FileNotFoundError):
                if writable_by_others(self.file.stat()):
                    raise StoreUnsafe(f"other users of this computer can change {self.file}, so its keys are not trusted. "
                                      f"If nobody else touched it, run: chmod 600 {self.file}")
            state = normalize(super()._read())
            # A damaged profile must not poison the computer-wide store or block other profiles.
            if not isinstance(state.get("rev"), int) or not all(
                    isinstance(state[name], dict) for name in ("sessions", "tickets", "carried")):
                raise ValueError("invalid key store")
            if not all(isinstance(entry, dict) and isinstance(entry.get("addedBy", ""), str)
                       for entry in state["tickets"].values()):
                raise ValueError("invalid tickets")
            for device, row in state["sessions"].items():
                if not isinstance(row.get("label"), str):
                    row["label"] = device_label("")
                if (row.get("id") != device or not isinstance(row.get("expires"), (float, int))
                        or not isinstance(row.get("addedBy", ""), str)
                        or not all(isinstance(row.get(field), str) for field in ("sha256", "created"))
                        or not isinstance(row.get("profiles"), list) or not row["profiles"]
                        or not all(isinstance(profile, str) for profile in row["profiles"])):
                    raise ValueError("invalid session")
            legacy = state["legacy"]
            if legacy is not None and (not isinstance(legacy.get("sha256"), str)
                                       or not isinstance(legacy.get("devices"), dict)
                                       or not all(isinstance(row, dict) for row in legacy["devices"].values())):
                raise ValueError("invalid browser registry")
            return state
        except (OSError, ValueError, AttributeError) as exc:
            raise StoreUnsafe(f"{self.file} cannot be read ({type(exc).__name__})") from exc


def drop_invitations(state, devices):
    """An older bridge can still redeem a link in its profile file after the inviting browser is gone."""
    tickets = state["tickets"]
    expired = [key for key, entry in tickets.items() if entry.get("addedBy") in devices]
    for key in expired:
        del tickets[key]
    return bool(expired)


def end_access(state, devices):
    """Disconnect these browsers in one state, or everyone and every unused link (None). True when it changed."""
    if devices is None:
        state["legacy"], state["tickets"], state["chat"] = None, {}, None
    dropped = devices is None or drop_invitations(state, devices)
    legacy = (state["legacy"] or {}).get("devices", {})
    rows = [row for held in (state["sessions"], legacy) for key, row in held.items()
            if (devices is None or key in devices) and not row.get("revoked")]
    for row in rows:
        row["revoked"] = True
    return dropped or bool(rows)


def legacy_code(legacy, row):
    """The digest of the shared code a v1 browser holds: its own when it came from another profile's store."""
    return row.get("sha256", legacy["sha256"])


def merge_sessions(state, old):
    """Add an older store's browsers. A browser disconnected in either store stays disconnected."""
    for key, row in old["sessions"].items():
        if row.get("kind") == "probe":
            continue
        held = state["sessions"].setdefault(key, dict(row))
        if row.get("revoked"):
            held["revoked"] = True
    for key in [key for key, row in state["sessions"].items() if row.get("revoked")]:
        PairingStore._revoke_with_descendants(state, key)


def merge_legacy(state, old, before):
    """Add an older store's v1 browsers the first time (``before`` is None), afterwards only its disconnections."""
    theirs = old["legacy"] or {"sha256": None, "devices": {}}
    code, mine = theirs["sha256"], state["legacy"]
    if before is not None:
        for key, row in (mine or {"devices": {}})["devices"].items():
            if legacy_code(mine, row) == before["code"] and (
                    code != before["code"] or theirs["devices"].get(key, {}).get("revoked")):
                row["revoked"] = True
        return
    if code is None:
        return
    if mine is None:
        mine = state["legacy"] = {"sha256": code, "devices": {}}
    for key, row in theirs["devices"].items():
        held = mine["devices"].get(key)
        if held is not None and legacy_code(mine, held) == code:
            held["revoked"] = bool(held.get("revoked") or row.get("revoked"))
        elif held is None or (not row.get("revoked") and (
                held.get("revoked") or (held.get("lastSeen") or "") < (row.get("lastSeen") or ""))):
            # One browser under two codes holds the one it used last.
            mine["devices"][key] = {**row, "sha256": code}


class PairingStore(KeyFile):
    """The computer's key store, reached from any profile's home."""

    def __init__(self, home):
        self.root = computer_root(home)
        super().__init__(self.root / "oymessage" / "pairing.json")
        try:
            self._tighten()
            self._carry_over()
        except (StoreUnsafe, OSError) as exc:
            # Opening never stops Hermes from starting. Every read of an unsafe store still refuses.
            logger.warning("OyMessage key store: %s", exc)

    def _tighten(self):
        """Only this user may enter the folder and read the file."""
        for path, mode in ((self.directory, 0o700), (self.file, 0o600)):
            with suppress(FileNotFoundError):
                info = path.stat()
                if info.st_mode & 0o077 and (path == self.directory or not writable_by_others(info)):
                    path.chmod(mode)

    def _profile_files(self):
        """The stores older plugins kept inside each profile, by profile name."""
        return [(path.parent.parent.name, KeyFile(path))
                for path in sorted((self.root / "profiles").glob("*/oymessage/pairing.json"))]

    def skipped(self):
        """Why an older profile store was not carried over, one line each."""
        reasons = []
        for _name, old in self._profile_files():
            try:
                old._read()
            except StoreUnsafe as exc:
                reasons.append(str(exc))
        return reasons

    def _news(self, state):
        """Profile stores that changed since they were merged, the one used last first."""
        found = []
        for name, old in self._profile_files():
            with suppress(StoreUnsafe):
                row = old._read()
                before = state["carried"].get(name)
                if before is None or before["rev"] != row["rev"]:
                    found.append(((old.stamp() or (0, 0))[1], name, row, before))
        return sorted(found, key=lambda item: item[0], reverse=True)

    def _carry_over(self):
        """Merge the per-profile stores of older plugins into this one.

        The old files stay as they are, because an older bridge may still be running on one: taking its file
        away would disconnect its browsers. The merge and its marker are one atomic write, so a crash leaves
        either the old state or the finished one. A store that changes later is merged again, which can add
        browsers and disconnect them but never brings a disconnected one back. Links are not carried: they
        live five minutes.
        """
        if not self._news(self._read()):
            return
        own = (self.stamp() or (0, 0))[1]
        with self._write() as state:
            news = self._news(state)  # Another process may have merged them while this one waited for the lock.
            if not news:
                raise Unchanged
            for used, _name, old, before in news:
                if before is None and old["installationId"] and (not state["installationId"] or used > own):
                    state["installationId"], own = old["installationId"], used
            for _used, name, old, before in news:
                merge_sessions(state, old)
                merge_legacy(state, old, before)
                state["carried"][name] = {"rev": old["rev"], "code": (old["legacy"] or {}).get("sha256")}

    def _ended(self, devices):
        """After a disconnection here: older bridges that still read a profile store, and push, must hear of it too."""
        for _name, old in self._profile_files():
            with suppress(StoreUnsafe, OSError):
                with old._write() as state:
                    if not end_access(state, devices):
                        raise Unchanged
        self._forget_push(devices)

    @staticmethod
    def _prune(state, moment):
        state["tickets"] = {key: row for key, row in state["tickets"].items() if row["expires"] > moment}
        state["sessions"] = {
            key: row for key, row in state["sessions"].items()
            if not (row.get("kind") == "probe" and row["expires"] <= moment)
        }
        if state["chat"] and state["chat"]["expires"] <= moment:
            state["chat"] = None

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

    def issue_chat_link(self, profiles):
        """A link for the chat that asked. It waits for that chat's yes and ends the chat link before it."""
        if not profiles:
            raise ValueError("A link needs at least one profile")
        ticket = secrets.token_urlsafe(32)
        with self._write() as state:
            chat_link.make(state, digest(ticket), profiles, clock())
        return ticket

    def chat_link_state(self, ticket):
        """The link's record while it holds the slot, and whether its five minutes still run."""
        state, key = self._read(), digest(ticket)
        return chat_link.named(state, key), chat_link.live(state, key, clock()) is not None

    def answer_chat_link(self, ticket, asks, yes):
        with self._write() as state:
            link = chat_link.live(state, digest(ticket), clock())
            if link is None or not chat_link.answer(link, asks, yes):
                raise Unchanged
            return True
        return False

    def drop_chat_link(self, ticket):
        with self._write() as state:
            if chat_link.named(state, digest(ticket)) is None:
                raise Unchanged
            state["chat"] = None

    def connected_by(self, ticket):
        """The label of the browser this link connected, or None."""
        key = digest(ticket)
        return next((row["label"] for row in self._read()["sessions"].values()
                     if row.get("ticket") == key and not row.get("revoked")), None)

    def sessions(self):
        moment = clock()
        state = self._read()
        rows = []
        for row in state["sessions"].values():
            if row.get("kind") == "probe":
                continue
            status = "revoked" if row.get("revoked") else "expired" if row["expires"] <= moment else "active"
            item = {**{key: value for key, value in row.items() if key not in ("sha256", "ticket")}, "status": status}
            parent = state["sessions"].get(row.get("addedBy", ""))
            if parent:
                item["addedByLabel"] = parent["label"]
            rows.append(item)
        return sorted(rows, key=lambda row: row["created"])

    def known(self):
        """How many browsers can connect now, and how many were disconnected or ran out. Counts only."""
        rows = [row["status"] for row in self.sessions()]
        active = rows.count("active") + len(self.legacy_browsers())
        return active, len(rows) - rows.count("active")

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
                revoked = set(legacy)
                ended = sum(not other.get("revoked") for other in legacy.values())
                end_access(state, revoked)
                result = {"id": row["deviceId"], "label": row["label"], "legacy": True, "ended": ended}
            else:
                revoked = self._revoke_with_descendants(state, row["id"])
                result = {"id": row["id"], "label": row["label"], "legacy": False, "ended": 0}
        self._ended(revoked)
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
        drop_invitations(state, revoked)
        return revoked

    def revoke_all(self):
        """Stop every browser: the legacy code, unused tickets and all sessions."""
        with self._write() as state:
            end_access(state, None)
        self._ended(None)

    def _forget_push(self, devices):
        """An unpaired browser's push subscription goes with it, whichever profile served it (None: every browser's)."""
        from .push import PushStore

        for path in (self.file.with_name("push.json"), *(self.root / "profiles").glob("*/oymessage/push.json")):
            PushStore(path.parent.parent).drop(devices)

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

    def has_ticket(self, ticket, secret=None):
        """True for an unused link, and for a used one repeated by the browser that used it."""
        if not isinstance(ticket, str) or not TOKEN_RE.fullmatch(ticket):
            return False
        state, key = self._read(), digest(ticket)
        return key in state["tickets"] or chat_link.live(state, key, clock()) is not None or self._repeated(state, key, secret) is not None

    @staticmethod
    def _repeated(state, key, secret):
        """The browser this link already connected, when the same browser asks again soon enough."""
        if secret is None:
            return None
        row = next((row for row in state["sessions"].values() if row.get("ticket") == key), None)
        moment = clock()
        if (row is None or not hmac.compare_digest(digest(secret), row["sha256"]) or row.get("revoked")
                or row["expires"] <= moment or not 0 <= moment - row.get("exchanged", 0) <= REPEAT_SECONDS):
            return None
        return row

    @staticmethod
    def _answer(state, row):
        return {
            "device": row["id"], "installationId": state["installationId"], "profile": row["profiles"][0],
            "profiles": row["profiles"], "expires": iso(row["expires"]),
        }

    def exchange(self, ticket, user_agent, allowed_profiles, secret=None, *, can_wait=False):
        """Consume a ticket and create one device session. Returns None when refused.

        A link from a chat creates it only after the chat's yes. Before that the answer is ``Waiting``, and a
        ``Refusal`` once the chat said no or a second browser came with the same link.

        ``secret`` is the browser's own (see ``strong_secret``): the answer carries no key, and the same ticket
        with the same secret gets the same answer again for ``REPEAT_SECONDS``. Without it the bridge makes the
        key and answers once, for the website version from before 25.12.

        A ticket that is not on file is refused from a plain read: no lock, no write.
        """
        if not isinstance(ticket, str) or not TOKEN_RE.fullmatch(ticket):
            return None
        if not self.has_ticket(ticket, secret):
            return None
        key = digest(ticket)
        moment = clock()
        answer = None
        label = device_label(user_agent)
        with self._write() as state:
            entry = state["tickets"].pop(key, None)
            link = chat_link.live(state, key, moment)
            if link is not None and set(link["profiles"]) <= set(allowed_profiles):
                if not can_wait:
                    return Refusal(410, "update-required")
                before = deepcopy(link)
                verdict = chat_link.knock(link, secret and digest(secret), label)
                if verdict is not chat_link.LET_IN:
                    answer = verdict if isinstance(verdict, chat_link.Waiting) else Refusal(410, verdict)
                    if link == before:
                        raise Unchanged
                    return answer
                entry, label, state["chat"] = link, link["asks"]["label"], None
            if entry is None:  # Used between the read and the lock, or a repeat.
                row = self._repeated(state, key, secret)
                if row is not None and set(row["profiles"]) <= set(allowed_profiles):
                    answer = self._answer(state, row)
                raise Unchanged
            self._prune(state, moment)
            if entry["expires"] <= moment or not set(entry["profiles"]) <= set(allowed_profiles):
                return None  # The ticket is removed either way, so a refused ticket is not retried.
            if entry.get("addedBy"):
                # A ticket left by a previous release may predate its parent's disconnection.
                parent = state["sessions"].get(entry["addedBy"])
                if not parent or parent.get("revoked") or parent["expires"] <= moment:
                    return None
            active = [row for row in state["sessions"].values() if not row.get("revoked") and row["expires"] > moment]
            if len(active) >= MAX_DEVICES:
                return None
            made = secrets.token_urlsafe(32) if secret is None else None
            seconds = PROBE_SECONDS if entry.get("probe") else SESSION_SECONDS
            row = {
                "id": str(uuid.uuid4()), "sha256": digest(made or secret), "profiles": entry["profiles"],
                "label": label, "created": iso(moment), "lastSeen": iso(moment),
                "expires": moment + seconds, "revoked": False, "ticket": key, "exchanged": moment,
            }
            if entry.get("addedBy"):
                row["addedBy"] = entry["addedBy"]
            if entry.get("probe"):
                row.update(kind="probe", label="doctor")
            if not state.get("installationId"):
                state["installationId"] = str(uuid.uuid4())
            state["sessions"][row["id"]] = row
            answer = self._answer(state, row)
            if made:
                answer["key"] = f"{row['id']}.{made}"
        return answer

    def authorize(self, credential, device_id, state=None):
        """Return the Grant for a browser credential, or a Refusal."""
        state = state or self._read()
        if not isinstance(credential, str):
            return UNKNOWN
        match = KEY_RE.fullmatch(credential)
        if match:
            session = state["sessions"].get(match.group(1))
            if session is None or not hmac.compare_digest(digest(match.group(2)), session["sha256"]):
                return UNKNOWN
            if device_id != session["id"]:
                return OTHER_DEVICE
            if session.get("revoked"):
                return DISCONNECTED
            if session["expires"] <= clock():
                return EXPIRED
            kind = "probe" if session.get("kind") == "probe" else "session"
            return Grant(kind, session["id"], frozenset(session["profiles"]), session["profiles"][0], session["expires"])
        legacy = state["legacy"]
        if not TOKEN_RE.fullmatch(credential) or not legacy or clock() >= LEGACY_SUNSET.timestamp():
            return UNKNOWN
        code = digest(credential)
        codes = {legacy["sha256"], *(legacy_code(legacy, row) for row in legacy["devices"].values())}
        if not any([hmac.compare_digest(code, known) for known in codes]):
            return UNKNOWN
        # Only browsers already registered under v1 keep the shared code; a new or revoked ID is refused.
        row = legacy["devices"].get(device_id)
        if row is None or row.get("revoked") or not hmac.compare_digest(code, legacy_code(legacy, row)):
            return DISCONNECTED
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
            return [{key: value for key, value in row.items() if key != "sha256"}] if row and not row.get("revoked") else []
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
                revoked = {target}
            else:
                row = state["sessions"].get(target)
                if row is None or row.get("kind") == "probe" or not set(row["profiles"]) & grant.profiles:
                    raise KeyError(target)
                revoked = self._revoke_with_descendants(state, target)
        self._ended(revoked)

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
                try:
                    grant = self.store.authorize(self.credential, self.device_id)
                except StoreUnsafe:
                    grant = STORE_UNSAFE
                if isinstance(grant, int):
                    self.refused = DISCONNECTED if self.authorized and grant == 401 else grant
                else:
                    self.authorized = True
                    self.expires = grant.expires
            if self.refused is None and clock() >= self.expires:
                self.refused = EXPIRED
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
    print("Наведите камеру телефона на код или откройте ссылку на нужном устройстве. Она работает 5 минут и один раз.")
    print("Point your phone's camera at the code, or open the link on the device you want to connect. "
          "It works once, for 5 minutes.")
    qr = terminal_qr(link)
    print(f"\n{qr}" if qr else "(No QR code: this Hermes has no qrcode package. The link works the same.)")
    print(link)


def open_browser(link):
    """Open the link in this computer's own browser. False without a person at a screen here to see it."""
    if not sys.stdout.isatty() or os.environ.get("SSH_CONNECTION"):
        return False
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    try:
        if os.path.basename(getattr(webbrowser.get(), "name", "") or "") in TEXT_BROWSERS:
            return False
        return webbrowser.open(link)
    except (webbrowser.Error, OSError):
        return False


def hand_over(link, profile, *, show=False):
    """Give the person their one-time link: the browser here opens it, otherwise (or with ``show``) it is printed.

    An opened link is not printed, so it stays out of the terminal's history. It is never logged.
    """
    if show or not open_browser(link):
        print_link(link)
        return
    print("В браузере открылась страница OyMessage. Нажмите на ней «Подключить».")
    print("OyMessage has opened in your browser. Press “Connect” there.")
    print("Не открылась или нужна ссылка для другого устройства / It did not open, or you need a link for another device:")
    print(f"  hermes -p {profile} oymessage pair --link")


def configure_cli(parser):
    commands = parser.add_subparsers(dest="oymessage_command", required=True)
    from .host_admin import add_admin_commands

    add_admin_commands(commands)
    pair = commands.add_parser("pair", help="Connect one browser: opens it here, or prints a one-time link")
    action = pair.add_mutually_exclusive_group()
    action.add_argument("--rotate", action="store_true", help="Disconnect every browser, then print a new link")
    action.add_argument("--revoke", action="store_true", help="Disconnect every browser and cancel unused links")
    pair.add_argument("--link", action="store_true", help="Print the link and QR code instead of opening a browser here")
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


def tells_unsafe_store(command):
    """A key store that cannot be used is one plain sentence for the person, not a traceback."""
    @wraps(command)
    def run(args):
        try:
            return command(args)
        except StoreUnsafe as exc:
            print(f"Nothing was done: {exc}")
            return 1
    return run


@tells_unsafe_store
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
    hand_over(connect_link(config, store.issue_ticket(profiles), profile=profiles[0]), profile, show=args.link)
    return 0


@tells_unsafe_store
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
