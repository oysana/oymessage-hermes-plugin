"""Restore missing OyMessage instructions when a chat continues in the app.

Hermes freezes each chat's system prompt. A chat may have just the card instructions,
or neither section. Hermes keeps injected context with the user message until compaction."""

from .panel_prompt import PANEL_PROMPT, ROLE_PROMPT
from .present import OYMESSAGE_CLIENT, PROMPT, from_app
from .sources import session_store
from .toolset import missing

SECTIONS = {PROMPT.partition(",")[0]: PROMPT, PANEL_PROMPT.partition(".")[0]: PANEL_PROMPT}
# A teammate's request reaches the holder's main chat, which another client may have made before it knew of panels or the role.
TEAMMATE_SECTIONS = {PANEL_PROMPT.partition(".")[0]: PANEL_PROMPT, ROLE_PROMPT.partition(".")[0]: ROLE_PROMPT}


def on_llm_call(session_id="", conversation_history=(), platform="", **_turn):
    if platform != OYMESSAGE_CLIENT or not from_app(platform) or missing():
        return None
    return untold(SECTIONS, session_id, conversation_history)


def untold(needed, session_id, history):
    """The sections this chat was not told yet, as context for the message that runs now."""
    for message in history or ():
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = str(message.get("api_content") or message.get("content"))
        needed = {mark: section for mark, section in needed.items() if mark not in text}
        if not needed:
            return None
    prompt = system_prompt(session_id)
    if prompt is None:
        return None
    context = "\n\n".join(section for mark, section in needed.items() if mark not in prompt)
    return {"context": context} if context else None


def system_prompt(session_id):
    """None when it cannot be read: a contract that may be there already is not sent twice."""
    try:
        with session_store() as store:
            row = store.sessions.get(session_id) if store is not None else None
        return None if row is None else row.system_prompt
    except Exception:
        return None
