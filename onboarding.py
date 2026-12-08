"""OyMessage-scoped suppression of Hermes' install-wide first-contact note.

Hermes stages the note on the agent (tui_gateway/prompt_turn.py) and returns None; skipping it for an OyMessage
session changes only what the model is told, never the reply. The patch is process-wide, so it touches nothing
unless the function looks exactly like the one it was written for, and every other session goes to Hermes as is.
"""

import importlib
import inspect

SOURCE = "oymessage"
NAME = "_stage_first_contact_onboarding_note"
PARAMETERS = ("session", "agent", "history_empty")


def _known_shape(function):
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    return tuple(p.name for p in parameters) == PARAMETERS and all(
        p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD for p in parameters
    )


def _is_oymessage(session):
    try:
        return str(session.get("source") or "").strip() == SOURCE
    except Exception:
        return False


def suppress_first_contact_note():
    """True when every module that holds the note function routes OyMessage sessions past it; else nothing changes."""
    holders = []
    for name in ("tui_gateway.server", "tui_gateway.prompt_turn"):
        try:
            module = importlib.import_module(name)
        except Exception:
            continue
        original = getattr(module, NAME, None)
        if original is not None:
            holders.append((module, original))
    fresh = [(module, original) for module, original in holders if not getattr(original, "_oymessage_scoped", False)]
    if not holders or not all(_known_shape(original) for _, original in fresh):
        return False
    for module, original in fresh:

        def scoped(session, agent, history_empty, original=original):
            if _is_oymessage(session):
                return None
            return original(session, agent, history_empty)

        scoped._oymessage_scoped = True
        scoped.__wrapped__ = original
        setattr(module, NAME, scoped)
    return True
