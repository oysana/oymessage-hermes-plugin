"""Web Push: a browser signed in to Hermes hears that a turn ended or needs the person while no tab is in view.

Standards: RFC 8030 (delivery), RFC 8292 (VAPID), RFC 8188 with RFC 8291 (aes128gcm payload encryption). It needs
only ``cryptography`` (a Hermes dependency) and the standard library; without ``cryptography`` push is off and the
routes answer 404, so the app hides its switch.

State lives in the launch profile's ``oymessage/push.json`` (0600): the VAPID private key, created on first use, and
one subscription per signed-in Hermes user and browser. A browser id is random, kept in localStorage by the page and
not a secret. Neither the key nor a subscription endpoint is ever logged. Push payloads never contain message text.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import struct
import sys
import threading
import time
import types
from collections import OrderedDict
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .store import JsonStore, Unchanged, now

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
except ImportError:  # pragma: no cover - every supported Hermes ships cryptography
    ec = None

logger = logging.getLogger(__name__)

AVAILABLE = ec is not None
RECORD_SIZE = 4096
TTL_SECONDS = 24 * 3600
VAPID_SECONDS = 12 * 3600
# RFC 8292 asks for a contact; the website is one and names no person.
VAPID_SUBJECT = "https://oymsg.vercel.app"
# The browsers' own push services. A signed-in browser could already run tools, so this is not a privilege line; it
# keeps the plugin from POSTing to arbitrary hosts a confused page hands it.
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
B64URL = re.compile(r"[A-Za-z0-9_-]+")
LANGS = ("ru", "en")
BROWSER_ID = re.compile(r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
LOCAL_OWNER = "local"
# A visible page keeps its presence for a short time; the page renews it while it is in view.
PRESENCE_SECONDS = 60.0
MAX_SUBSCRIPTIONS = 64
LINES = {
    "done": {"ru": "Ответ готов", "en": "Reply is ready"},
    "choice": {"ru": "Нужен ваш выбор", "en": "Your choice is needed"},
    "question": {"ru": "Агент ждёт вашего ответа", "en": "The agent is waiting for your reply"},
    "approval": {"ru": "Нужно ваше подтверждение", "en": "Your approval is needed"},
    "test": {"ru": "Уведомления работают", "en": "Notifications work"},
}


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text):
    if not isinstance(text, str) or not B64URL.fullmatch(text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hmac(key, data):
    return hmac.new(key, data, hashlib.sha256).digest()


def ece_encrypt(plaintext, ikm, salt, keyid=b"", rs=RECORD_SIZE):
    """RFC 8188 aes128gcm in a single record: a push message is far below one record."""
    if len(salt) != 16 or len(plaintext) + 17 > rs:
        raise ValueError("one aes128gcm record holds at most rs - 17 octets")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    header = salt + struct.pack(">IB", rs, len(keyid)) + keyid
    return header + AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)


def public_bytes(key):
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def webpush_encrypt(plaintext, ua_public, auth_secret, *, as_private=None, salt=None):
    """RFC 8291: only the browser that made the subscription can read the message."""
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = public_bytes(as_private)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = as_private.exchange(ec.ECDH(), ua_key)
    prk_key = _hmac(auth_secret, ecdh_secret)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    return ece_encrypt(plaintext, ikm, salt or os.urandom(16), keyid=as_public)


class Vapid:
    def __init__(self, key):
        self.key = key
        self.public_key = b64u(public_bytes(key))

    @classmethod
    def from_secret(cls, secret):
        return cls(ec.derive_private_key(int.from_bytes(secret, "big"), ec.SECP256R1()))

    def token(self, endpoint, moment):
        parts = urlsplit(endpoint)

        def part(value):
            return b64u(json.dumps(value, separators=(",", ":")).encode())

        signing = f"{part({'typ': 'JWT', 'alg': 'ES256'})}.{part({'aud': f'{parts.scheme}://{parts.netloc}', 'exp': int(moment) + VAPID_SECONDS, 'sub': VAPID_SUBJECT})}"
        r, s = decode_dss_signature(self.key.sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
        return f"{signing}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"

    def authorization(self, endpoint, moment):
        return f"vapid t={self.token(endpoint, moment)}, k={self.public_key}"


def push_host(endpoint):
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except (ValueError, AttributeError):
        return False
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https" and port in (None, 443) and not parts.username and not parts.password
        and any(host == name or (name.startswith(".") and host.endswith(name)) for name in PUSH_HOSTS)
    )


def parse_subscription(body):
    """A browser's PushSubscription JSON plus the app language, or ValueError."""
    if not isinstance(body, dict):
        raise ValueError("subscription must be an object")
    endpoint, keys = body.get("endpoint"), body.get("keys")
    if not isinstance(endpoint, str) or len(endpoint) > 1024 or not push_host(endpoint):
        raise ValueError("endpoint must be a browser push service URL")
    if not isinstance(keys, dict):
        raise ValueError("keys are missing")
    p256dh, auth = unb64u(keys.get("p256dh")), unb64u(keys.get("auth"))
    if len(auth) != 16:
        raise ValueError("auth must be 16 octets")
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)  # raises ValueError off the curve
    lang = body.get("lang", "ru")
    if lang not in LANGS:
        raise ValueError("lang must be ru or en")
    return {"endpoint": endpoint, "p256dh": b64u(p256dh), "auth": b64u(auth), "lang": lang}


def owner_key(provider="", user_id=""):
    """The signed-in Hermes user, or one local owner on a loopback Webapp without login."""
    provider, user_id = str(provider or ""), str(user_id or "")
    return f"{provider}\0{user_id}" if provider or user_id else LOCAL_OWNER


def device_id(owner, browser):
    """One browser of one signed-in user. The browser id itself is random and not a secret."""
    if not isinstance(browser, str) or not BROWSER_ID.fullmatch(browser):
        raise ValueError("browser id must be a UUID")
    return hashlib.sha256(f"{owner}\0{browser}".encode()).hexdigest()[:32]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = build_opener(_NoRedirect)


def deliver(subscription, message, vapid, *, urgency="normal", topic=None, moment=None, send=None):
    """POST one encrypted message to the push service. Returns its HTTP status, or 0 when it could not be reached."""
    body = webpush_encrypt(
        json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(),
        unb64u(subscription["p256dh"]), unb64u(subscription["auth"]),
    )
    headers = {
        "TTL": str(TTL_SECONDS), "Urgency": urgency, "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "Authorization": vapid.authorization(subscription["endpoint"], time.time() if moment is None else moment),
    }
    if topic:
        headers["Topic"] = topic
    request = Request(subscription["endpoint"], data=body, headers=headers, method="POST")
    try:
        with (send or _opener.open)(request, timeout=10) as response:
            return response.status
    except HTTPError as exc:
        return exc.code
    except (URLError, OSError, ValueError):
        return 0


class PushStore(JsonStore):
    def __init__(self, home):
        super().__init__(Path(home) / "oymessage" / "push.json", lambda: {"version": 1, "vapid": None, "subscriptions": {}})

    def vapid(self):
        secret = (self._read().get("vapid") or {}).get("d")
        if secret is None:
            with self._write() as state:
                if state.get("vapid"):
                    secret = state["vapid"]["d"]
                    raise Unchanged
                key = ec.generate_private_key(ec.SECP256R1())
                secret = b64u(key.private_numbers().private_value.to_bytes(32, "big"))
                state["vapid"] = {"d": secret, "created": now()}
        return Vapid.from_secret(unb64u(secret))

    def subscriptions(self):
        return dict(self._read().get("subscriptions") or {})

    def subscribed(self, device):
        return device in (self._read().get("subscriptions") or {})

    def subscribe(self, device, subscription, *, owner=None, browser=None):
        """One subscription per device: a new one replaces the old and drops another user's row for the same browser."""
        with self._write() as state:
            rows = state["subscriptions"]
            for key in [key for key, row in rows.items() if browser is not None and key != device and row.get("browser") == browser]:
                del rows[key]
            if device not in rows and len(rows) >= MAX_SUBSCRIPTIONS:
                oldest = min(rows, key=lambda key: rows[key].get("created") or "")
                del rows[oldest]
            rows[device] = {**subscription, "owner": owner, "browser": browser, "created": now()}

    def drop(self, devices=None, *, endpoint=None, owner=None):
        """Forget the given devices' subscriptions (all when ``devices`` is None).

        With ``endpoint`` a device's subscription goes only while it still names that endpoint, so a push service's
        404 for an old subscription never removes the one the browser made since.
        """
        if not self.file.exists():
            return
        with self._write() as state:
            rows = state["subscriptions"]
            gone = [
                key for key, row in rows.items()
                if (devices is None or key in devices)
                and (endpoint is None or row["endpoint"] == endpoint)
                and (owner is None or row.get("owner") == owner)
            ]
            if not gone:
                raise Unchanged
            for key in gone:
                del rows[key]


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _present_calls(message):
    """The arguments of each oy_present call in an assistant message, direct or through Hermes's tool_call wrapper."""
    for call in message.get("tool_calls") or ():
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        arguments = _json(function.get("arguments"))
        if function.get("name") == "oy_present":
            yield arguments
        elif function.get("name") == "tool_call" and isinstance(arguments, dict):
            for inner in arguments.get("calls") or ():
                if isinstance(inner, dict) and inner.get("name") == "oy_present":
                    yield _json(inner.get("arguments"))


def asked_choice(messages):
    """True when this turn showed an OyMessage choice or form card: its answer is the person's next message."""
    turn = []
    for message in reversed(messages or ()):
        if not isinstance(message, dict) or message.get("role") == "user":
            break
        turn.append(message)
    for message in turn:
        if message.get("role") == "tool":
            # oy_present's own result: the card the person now sees
            result = _json(message.get("content"))
            card = result.get("card") if isinstance(result, dict) and result.get("ok") is True else None
            if isinstance(card, dict) and card.get("kind") in ("choice", "form"):
                return True
            continue
        if any(isinstance(args, dict) and args.get("kind") in ("choice", "form") for args in _present_calls(message)):
            return True
    return False


def message_for(reason, *, agent, title, lang, profile, session_key):
    line = LINES[reason][lang]
    title = " ".join((title or "").split())[:80]
    # The sender is the agent's own Hermes name, never "Оу" (the app is OyMessage). The default profile without
    # a display name is "Мой Hermes" / "My Hermes".
    sender = agent or ("Мой Hermes" if lang == "ru" else "My Hermes")
    if reason == "test":
        return {"title": sender, "body": line, "url": "/home", "tag": "oy-test"}
    return {
        "title": sender, "body": f"{title} · {line}" if title else line,
        "url": f"/chats/hc-{profile}?session={quote(session_key, safe='')}",
        "tag": "oy-" + hashlib.sha256(session_key.encode()).hexdigest()[:20],
    }


def topic_for(session_key):
    """RFC 8030 Topic: a newer message for the same session replaces one the browser has not fetched yet."""
    return b64u(hashlib.sha256(session_key.encode()).digest()[:24])


def session_profile():
    """The profile of the calling turn, read from Hermes's task-local session context."""
    try:
        from gateway.session_context import get_session_env
        name = get_session_env("HERMES_SESSION_PROFILE", "")
        if isinstance(name, str) and name:
            return name
    except Exception:
        pass
    try:
        from hermes_constants import get_hermes_home, profile_name_for_home
        return profile_name_for_home(get_hermes_home()) or "default"
    except Exception:
        return ""


def locate_session(session_key, profile=None):
    """(profile, home, session) for a chat of a served profile, through public Hermes storage."""
    if not isinstance(session_key, str) or not session_key:
        return None
    profile = profile or session_profile()
    if not profile:
        return None
    try:
        from persistence_assembly import profile_scope
        home = profile_scope(profile=profile).profile_dir
    except Exception:
        return None
    return profile, home, {"session_key": session_key, "title": None}


def session_platform(platform=""):
    try:
        from gateway.session_context import get_session_env
        value = get_session_env("HERMES_SESSION_PLATFORM", "")
        if isinstance(value, str) and value:
            return value
    except Exception:
        pass
    return platform or ""


def cron_delivers_local():
    try:
        from cron.plugin_api import delivery_platforms
        return "local" in (delivery_platforms() or ())
    except Exception:
        return False


class Hub:
    """Who is looking, and the queue that tells everyone else.

    ``presence`` follows the page's visibility reports: a browser counts as watching while its visible report has not
    expired (a short lease the page renews), and gets no push. Hooks only enqueue; one daemon thread looks the
    session up, encrypts and POSTs, so an agent thread never waits on the network.
    """

    def __init__(self, launch_home, *, send=None, clock=time.time):
        self.launch_home = Path(launch_home).resolve()
        self.store = PushStore(self.launch_home)
        self.send = send
        self.clock = clock
        self._lock = threading.Lock()
        self._presence = {}
        self._seen = OrderedDict()
        self._queue = queue.SimpleQueue()
        self._worker = None

    def attach(self, device):
        self.set_presence(device, True)
        return object()

    def set_visible(self, device, token, visible):
        self.set_presence(device, visible)

    def detach(self, device, token):
        self.clear_presence(device)

    def set_presence(self, device, visible):
        with self._lock:
            if visible:
                self._presence[device] = self.clock() + PRESENCE_SECONDS
            else:
                self._presence.pop(device, None)

    def clear_presence(self, device):
        with self._lock:
            self._presence.pop(device, None)

    def watching(self, device):
        with self._lock:
            until = self._presence.get(device)
            if until is None:
                return False
            if until <= self.clock():
                self._presence.pop(device, None)
                return False
            return True

    def turn_finished(self, session_key, messages=None, turn_id=None, located=None):
        reason = "choice" if asked_choice(messages) else "done"
        self._enqueue(("turn", session_key, turn_id or object()), session_key, reason, located)

    def needs_person(self, session_key, request_id, kind, located=None):
        self._enqueue(("ask", request_id or object()), session_key, "question" if kind == "clarify" else "approval", located)

    def _enqueue(self, key, session_key, reason, located=None):
        if not isinstance(session_key, str) or not session_key:
            return
        with self._lock:
            # Hermes may call one hook once per loaded copy of this plugin; one event is one push.
            if key in self._seen:
                return
            self._seen[key] = True
            while len(self._seen) > 512:
                self._seen.popitem(last=False)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run, name="oymessage-push", daemon=True)
                self._worker.start()
        self._queue.put((session_key, reason, located))

    def _run(self):
        while True:
            session_key, reason, located = self._queue.get()
            try:
                self.notify(session_key, reason, located)
            except Exception as exc:  # one failed push must not stop the next
                logger.warning("OyMessage push failed: %s", type(exc).__name__)

    def locate(self, session_key):
        return locate_session(session_key)

    def notify(self, session_key, reason, located=None):
        """Push to every subscribed browser that is not looking. Returns statuses."""
        located = located or self.locate(session_key)
        if located is None:
            return {}
        profile, home, session = located
        agent, title = describe(profile, home, session)
        statuses, vapid = {}, None
        for device, subscription in self.store.subscriptions().items():
            if self.watching(device):
                continue
            vapid = vapid or self.store.vapid()
            status = deliver(
                subscription,
                message_for(reason, agent=agent, title=title, lang=subscription.get("lang", "ru"), profile=profile, session_key=session_key),
                vapid, urgency="normal" if reason in ("done", "test") else "high",
                topic=topic_for(session_key), send=self.send,
            )
            statuses[device] = status
            if status in (404, 410):
                self.store.drop({device}, endpoint=subscription["endpoint"])
            # The endpoint is a credential and never logged; the derived device id is not reversible.
            logger.info("OyMessage push %s to %s: HTTP %s", reason, device[:8], status)
        return statuses

    def send_test(self, device):
        """Send one test push to a subscribed browser. Returns its status or None when it is not subscribed."""
        subscription = self.store.subscriptions().get(device)
        if subscription is None:
            return None
        profile = session_profile() or "default"
        status = deliver(
            subscription,
            message_for("test", agent=agent_name(profile, profile_home(profile)), title="",
                        lang=subscription.get("lang", "ru"), profile=profile, session_key=""),
            self.store.vapid(), send=self.send,
        )
        if status in (404, 410):
            self.store.drop({device}, endpoint=subscription["endpoint"])
        return status


def profile_home(profile):
    try:
        from persistence_assembly import profile_scope
        return profile_scope(profile=profile).profile_dir
    except Exception:
        return None


def agent_name(profile, home):
    """The agent's own Hermes name from its profile (profile.yaml display_name), never the app's name.

    The default profile without a display name returns "" so message_for can say "Мой Hermes" / "My Hermes".
    """
    if home:
        try:
            text = (Path(home) / "profile.yaml").read_text(encoding="utf-8")
            match = re.search(r"^display_name:\s*(.+?)\s*$", text, re.M)
            if match:
                value = match.group(1).strip().strip("\"'")
                if value:
                    return value
        except OSError:
            pass
    return "" if (profile or "default") == "default" else profile


def describe(profile, home, session):
    """The agent's display name and the session's title, best effort."""
    title = session.get("pending_title") or session.get("title")
    if not title:
        try:
            from persistence_assembly import open_persistence_reader
            with open_persistence_reader(home) as store:
                title = store.sessions.get_title(session["session_key"])
        except Exception:
            title = None
    return agent_name(profile, home), title if isinstance(title, str) else None


# Hermes loads this package twice in one process: as the agent plugin (whose hooks see turns) and from the dashboard
# (whose routes and hub hold subscriptions). Both reach the one Hub through this holder.
def _holder():
    return sys.modules.setdefault("_oymessage_push", types.ModuleType("_oymessage_push"))


def publish(hub):
    _holder().hub = hub


def current():
    return getattr(_holder(), "hub", None)


def start(home):
    hub = current()
    if hub is None and AVAILABLE:
        hub = Hub(home)
        publish(hub)
    return hub


def on_turn_end(session_id=None, conversation_history=None, turn_id=None, platform=None, **_kwargs):
    hub = current()
    if hub is None or not session_id:
        return
    try:
        from hermes_cli.plugin_session import fork_origin, in_delegated_child
        if in_delegated_child() or fork_origin():
            return
    except Exception:
        pass
    kind = session_platform(platform)
    if kind == "cron" and not cron_delivers_local():
        return
    if kind not in ("local", "cron"):
        return
    hub.turn_finished(session_id, conversation_history, turn_id, locate_session(session_id))


def on_human_input(session_key=None, request_id=None, kind=None, platform=None, **_kwargs):
    hub = current()
    if hub is None or not session_key:
        return
    if session_platform(platform) != "local":
        return
    hub.needs_person(session_key, request_id, kind, locate_session(session_key))
