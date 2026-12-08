"""oy_present: the one tool through which an agent shows a card in an OyMessage chat.

The card is an OpenUI Lang program drawn by openuiChatLibrary (@openuidev/react-ui); OyMessage only skins it (owner rule
2026-11-26: GenUI = OpenUI). The plugin checks the program against the library's own signatures (openui.py), so an
invalid call returns an error that names the problem in the same turn and the model repairs it before the person sees
anything. A valid call returns the normalized program, which is what the browser renders, live and from history.
"""

import json
import uuid

from .openui import normalize_chat_program

OYMESSAGE_CLIENT = "oymessage"
MESSAGING_SURFACES = frozenset({
    "telegram", "discord", "slack", "whatsapp", "signal", "matrix", "email", "sms", "mattermost", "imessage", "line",
    "wechat", "feishu", "dingtalk", "teams", "webhook", "api_server", "homeassistant",
})
FALLBACK_LIMIT = 4000

DESCRIPTION = (
    "OyMessage chats only: show the user a native card instead of a long text. Use it when the answer has structure: "
    "a comparison or prices (Table), numbers over time (BarChart, LineChart), a plan (Steps), options to pick from "
    "(Buttons with @ToAssistant), details to fill in (Form). Not for greetings, thanks, short answers or plain "
    "conversation. One card per answer. openui is the card as an OpenUI Lang program (root = Card([...]), positional "
    "arguments, see the oy-genui skill); fallback_text is the same content as plain text. If the result has an error, "
    "fix exactly that and call again with the whole program. Never ask for passwords, card data, PINs or one-time codes."
)

PARAMETERS = {
    "type": "object",
    "properties": {
        "openui": {
            "type": "string",
            "description": "The card as an OpenUI Lang program, one statement per line, starting with root = Card([...]). "
                           "No code fences, no prose.",
        },
        "fallback_text": {"type": "string", "description": "Required. The same content as plain Markdown text."},
    },
    "required": ["openui", "fallback_text"],
}

SCHEMA = {"name": "oy_present", "description": DESCRIPTION, "parameters": PARAMETERS}

PROMPT = """You are talking to the user in OyMessage, a chat app that draws native cards. When an answer has structure \
(a comparison, prices, a plan, options to pick from, details to fill in, numbers over time), show it with the \
oy_present tool: openui is the card written in OpenUI Lang, fallback_text is the same content as plain text. \
Greetings, thanks, short answers and small talk stay plain text. One card per answer.
OpenUI Lang: one statement per line, name = Expression; root = Card([...]); arguments are positional, never name: value; \
strings in double quotes; every name you define is used. Common components (the oy-genui skill's reference.md has all):
CardHeader(title, subtitle?) TextContent(text) Table([Col(label, [values], "number"?)]) \
BarChart(labels, [Series(name, [numbers])]) LineChart(labels, [Series(name, [numbers])]) Steps([StepsItem(title, details)]) \
ListBlock([ListItem(title, subtitle?)]) Buttons([Button(label, action?, "primary"?)], "column"?) \
Form(name, Buttons([Button(label, @ToAssistant(text), "primary")]), [FormControl(label, input, hint?)]) \
Input(name, placeholder?, "text"|"email"|"number"|"url"?) TextArea(name, placeholder?) \
Select(name, [SelectItem(value, label)]) DatePicker(name) OptionCards(name, "single", [OptionCard(value, title, subtitle?)])
Examples:
root = Card([h, t])
h = CardHeader("Тарифы")
t = Table([Col("Тариф", ["Базовый", "Макс"]), Col("Цена, ₸", [3000, 9000], "number")])

root = Card([CardHeader("Где ужинаем?"), Buttons([Button("Navat", @ToAssistant("Navat")), Button("Line Brew", @ToAssistant("Line Brew"))], "column")])

root = Card([CardHeader("Запись к врачу"), f])
f = Form("visit", Buttons([Button("Записаться", @ToAssistant("Записаться"), "primary")]), [name, day])
name = FormControl("Имя", Input("name"))
day = FormControl("Дата", DatePicker("date"))
Rules: when the user will pick one option (на выбор, чтобы я выбрал, выбери, какой лучше), use Buttons with \
@ToAssistant("<option>") on each option, or OptionCards inside a Form, so the tap comes back to you as the user's next \
message. Comparisons and exact values use Table. Forms use Form with a label on every field and a submit Button with \
@ToAssistant; the values come back with the next message. Never ask for passwords, card data, PINs or one-time codes. \
Actions are only @ToAssistant, @OpenUrl, @Set and @Reset; no Query, Mutation or @Run.
If the result has an error, fix exactly that and call oy_present again with the whole program. If oy_present is not \
in your tool list, call it through tool_call as {"calls": [{"name": "oy_present", "arguments": {...}}]} without searching.
After a successful call write at most one short sentence. Never print the program, ```openui blocks, HTML or JSON as \
text, and never mention oy_present, tools or how the card was made: speak to the user in their language about the content."""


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


def _is_oymessage(info) -> bool:
    """A session the OyMessage app made: it names itself on session.create (policy sessions), and the gateway's own
    session.create path runs it on the platform named by its source, which the app sets to oymessage."""
    return info.get("client") == OYMESSAGE_CLIENT or info.get("platform") == OYMESSAGE_CLIENT


def _client_name():
    """oymessage, another client's name, a messaging surface, or None when this Hermes cannot tell."""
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


def present(args, **_context) -> str:
    client = _client_name()
    if client is not None and client != OYMESSAGE_CLIENT:
        return json.dumps({"error": "oy_present draws cards only in OyMessage. Answer this user in plain text."})
    try:
        card = normalize(args)
    except ValueError as exc:
        return json.dumps({"error": str(exc), "fix": "Fix exactly that and call oy_present again with the whole program, "
                           "or answer in plain text."}, ensure_ascii=False)
    return json.dumps({
        "ok": True,
        "card_id": uuid.uuid4().hex[:12],
        "shown": "The user now sees this card. Add at most one short sentence; do not repeat its content.",
        "openui": card["openui"],
    }, ensure_ascii=False)


def prompt_section(info) -> str:
    return PROMPT if _is_oymessage(info) else ""
