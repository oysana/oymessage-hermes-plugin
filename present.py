"""oy_present: the one tool through which an agent shows a card in an OyMessage chat.

The card is an OpenUI Lang program: one of the twelve cards that say what the answer is (openui-cards.json), or the
openuiChatLibrary components that older chats hold. An invalid call returns an error that names the problem in the same
turn, so the model repairs it before the person sees anything. A valid call returns the program the browser draws.
"""

import json
import re
import uuid

from .openui import normalize_chat_program
from .openui_cards import CARDS
from .toolset import missing

OYMESSAGE_CLIENT = "oymessage"
MESSAGING_SURFACES = frozenset({
    "telegram", "discord", "slack", "whatsapp", "signal", "matrix", "email", "sms", "mattermost", "imessage", "line",
    "wechat", "feishu", "dingtalk", "teams", "webhook", "api_server", "homeassistant",
})
FALLBACK_LIMIT = 4000

DESCRIPTION = (
    "Show a card in OyMessage: comparison, options, plan, checklist, figures, chart, budget, schedule, weather, list to read, "
    "draft, form. Use it whenever the answer is one of these, not for small talk. openui is one line: root = Name(...). "
    "fallback_text is the same as plain text. If the result has an error, fix exactly that and call again."
)

PARAMETERS = {
    "type": "object",
    "properties": {
        "openui": {
            "type": "string",
            "description": "The card as an OpenUI Lang program, starting with root = Name(...). No code fences, no prose.",
        },
        "fallback_text": {"type": "string", "description": "Required. The same content as plain Markdown text."},
    },
    "required": ["openui", "fallback_text"],
}

SCHEMA = {"name": "oy_present", "description": DESCRIPTION, "parameters": PARAMETERS}

PROMPT = """You are talking to the user in OyMessage, a chat app that draws native cards. When your answer is a list, steps, \
several items or several figures, or a text to send, call the oy_present tool instead of writing it out: a numbered or bulleted \
list in plain text is always wrong here. Greetings, thanks, one-fact answers, translations and small talk stay plain text. One card per answer.
Pick the card by what the answer is:
Compare(title, columns, rows, more?) two or more things side by side. more: best, note, source, actions
Options(title, [{title, detail?, price?, rating?, badge?, image?, url?}], more?) the user picks one: places, gifts, films, names. more: multiple, submit, note, actions
Plan(title, [{title, detail?, when?, done?}], more?) steps in order: a recipe, a training or study plan, instructions, what to do when something happens
Checklist(title, [{title, detail?, group?, done?}], more?) things to buy, pack, bring or do, documents to collect
Facts(title, [{label, value, change?, goal?}], more?) a few figures or details about one thing, a calculation result
Trend(title, labels, [{name, values: [6200, 8100]}], more?) numbers over time, plain numbers without units. more: unit, goal, note
Breakdown(title, [{label, value: 200000, detail?}], more?) where a total goes: spending, a budget. value is a plain number without a unit. more: unit, limit
Agenda(title, [{title, start, end?, place?, detail?}], more?) events with a day or time, a timetable, a trip by hours, start like "2026-12-26T15:00"
Weather(title, [{label, sky, high, low?, detail?}], more?) sky: "clear"|"partly"|"cloudy"|"rain"|"snow"|"storm"|"fog"|"wind". more: now, note
Digest(title, [{title, detail?, url?, from?}], more?) several items to read about: news, books, sights, facts on each
Draft(title, text, more?) a message or letter the user will send. more: to, subject, actions
Ask(title, [{name, label, type?, options?, hint?, required?}], more?) details you need from the user. type: "text"|"long"|"number"|"phone"|"email"|"url"|"date"|"time"|"choice"|"choices"|"yesno". more: submit, note
How to write it: openui is one line, root = Name(...), with one of the names above. Arguments go in this order without names. Rows are objects \
{title: "..."}. more is one object at the end, for example {note: "..."}. Strings in straight double quotes. Prices keep their \
currency ("3 000 ₸"). note is one short line. actions are up to three short sentences the user may want to send next.
root = Options("Где ужинаем?", [{title: "Navat", detail: "Чайхана в центре", price: "от 6 000 ₸"}, {title: "Line Brew", detail: "Стейки", price: "от 12 000 ₸"}])
root = Compare("Тарифы", ["Тариф", "Цена", "Интернет"], [["Базовый", "3 000 ₸", "5 ГБ"], ["Макс", "9 000 ₸", "50 ГБ"]], {best: "Базовый"})
root = Ask("Запись к врачу", [{name: "name", label: "Имя"}, {name: "date", label: "Дата", type: "date"}], {submit: "Записаться"})
fallback_text is the same content as plain text. Never ask for passwords, card data, PINs or one-time codes.
If the result has an error, fix exactly that and call oy_present again with the whole program. If oy_present is not \
in your tool list, call it through tool_call as {"calls": [{"name": "oy_present", "arguments": {...}}]} without searching.
After a successful call write at most one short sentence. Never print the program, HTML or JSON as text, and never mention \
oy_present, tools or how the card was made: speak to the user in their language about the content."""


def normalize(args) -> dict:
    """The card the browser draws ({openui, fallback_text}), or ValueError naming what to fix."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object with openui and fallback_text")
    if "openui" not in args and "kind" in args:
        raise ValueError("oy_present takes {openui, fallback_text}: write the card as an OpenUI Lang program")
    fallback = args.get("fallback_text")
    if not isinstance(fallback, str) or not fallback.strip():
        raise ValueError("fallback_text is required: the same content as plain text")
    return {"openui": normalize_chat_program(args.get("openui")), "fallback_text": fallback.strip()[:FALLBACK_LIMIT]}


def is_oymessage(info) -> bool:
    """A session the OyMessage app made: it names itself on session.create (policy sessions), and the gateway's own
    session.create path runs it on the platform named by its source, which the app sets to oymessage."""
    return info.get("client") == OYMESSAGE_CLIENT or info.get("platform") == OYMESSAGE_CLIENT


def turn_client_name():
    """The app that sent the running message, as its connection named itself, or None when that cannot be told."""
    try:
        from hermes_cli.plugin_session import turn_client

        if client := turn_client():
            return client.get("name")
    except Exception:
        pass  # an older Hermes
    return connection_name()


def connection_name():
    """`hermes serve` runs a turn without telling turn_client who sent it, but the turn holds the connections that watch the
    chat. Which one of several sent the message is not recorded, so they count only when all have one name."""
    try:
        from tui_gateway.transport import current_transport

        transport = current_transport()
        peers = transport.transports() if hasattr(transport, "transports") else [transport]
        names = {(getattr(peer, "client_identity", None) or {}).get("name") for peer in peers}
    except Exception:
        return None
    return names.pop() if len(names) == 1 else None


def from_app(platform) -> bool:
    """The running message came from OyMessage. A browser that does not name itself is known only in a chat the app made."""
    name = turn_client_name()
    return name == OYMESSAGE_CLIENT if name else platform == OYMESSAGE_CLIENT


def _client_name():
    """oymessage, another client's name, a messaging surface, or None when this Hermes cannot tell."""
    if turn_client_name() == OYMESSAGE_CLIENT:
        return OYMESSAGE_CLIENT
    try:
        from hermes_cli.plugin_session import session_client
    except ImportError:
        return None
    try:
        client = session_client()
    except Exception:
        return None
    if client:
        return client.get("name") or None
    try:
        from hermes_cli.plugin_session import session_surface
        surface = session_surface()
    except Exception:
        return None
    if surface == OYMESSAGE_CLIENT:
        return OYMESSAGE_CLIENT
    return surface if surface in MESSAGING_SURFACES else None


def _example(args):
    """A whole program of the card the model was writing. Copying a shape is easier than following a sentence about it."""
    source = args.get("openui") if isinstance(args, dict) else None
    named = next((name for name in re.findall(r"\b([A-Z][a-z]+)\(", source) if name in CARDS), None) if isinstance(source, str) else None
    return CARDS[named]["example"] if named else None


def present(args, **_context) -> str:
    client = _client_name()
    if client is not None and client != OYMESSAGE_CLIENT:
        return json.dumps({"error": "oy_present draws cards only in OyMessage. Answer this user in plain text."})
    try:
        card = normalize(args)
    except ValueError as exc:
        answer = {"error": str(exc), "fix": "Fix exactly that and call oy_present again with the whole program, or answer in plain text."}
        if example := _example(args):
            answer["example"] = example
        return json.dumps(answer, ensure_ascii=False)
    return json.dumps({
        "ok": True,
        "card_id": uuid.uuid4().hex[:12],
        "shown": "The user now sees this card. Add at most one short sentence; do not repeat its content.",
        "openui": card["openui"],
    }, ensure_ascii=False)


def prompt_section(info) -> str:
    return PROMPT if is_oymessage(info) and not missing() else ""
