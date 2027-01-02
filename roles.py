"""Who may do what only one agent may do. The person gives a role away; no agent tool does.

Hermes functions used here: ``hermes_constants.get_default_hermes_root``, ``hermes_cli.profiles.list_profile_names`` and
``hermes_cli.profiles.get_profile_dir``."""

import json
import logging
from pathlib import Path

from .store import atomic_write

log = logging.getLogger(__name__)
RIGHTS = {"panels": "oy"}  # a right: the one role that has it
FIRST = "default"  # holds a role nobody was given, or whose profile is gone


class RoleDenied(ValueError):
    pass


class ProfileMissing(LookupError):
    pass


def _file():
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root() / "oymessage" / "roles.json"


def _profiles():
    from hermes_cli.profiles import list_profile_names

    return list_profile_names()


def holders():
    """{role: the profile that holds it}"""
    try:
        saved = json.loads(_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = {}
    except (OSError, ValueError):
        log.warning("OyMessage cannot read %s, so %s holds every role", _file(), FIRST, exc_info=True)
        saved = {}
    saved = saved if isinstance(saved, dict) else {}
    live = _profiles()
    return {role: saved[role] if saved.get(role) in live else FIRST for role in sorted(set(RIGHTS.values()))}


def assign(role, profile):
    if profile not in _profiles():
        raise ProfileMissing(profile)
    state = {**holders(), role: profile}
    atomic_write(_file(), lambda stream: json.dump(state, stream))
    return state


def holder(right):
    return holders()[RIGHTS[right]]


def holds(right, home):
    """`home` is the Hermes home the call runs in. A profile's name can come from an environment variable, its home cannot."""
    from hermes_cli.profiles import get_profile_dir

    return Path(home).resolve() == get_profile_dir(holder(right)).resolve()


def refusal(right, home):
    """What a profile without the right is told, or None when it has it."""
    if holds(right, home):
        return None
    name = holder(right)
    return (f"Nothing changed. Only the agent with the Oy role makes, changes or deletes Home panels. Now it is {name!r}, not you. Do not retry. "
            f"Ask it once: message_agent with target {name!r} and a message that has the full panel definition as JSON "
            "(id, kind, title, spec, source), or the id to delete, and why. Its answer comes back to you. "
            "Without message_agent (a side chat, a scheduled run, a subagent) finish and say that the person can ask for it in your main chat")


def require(right, home):
    if why := refusal(right, home):
        raise RoleDenied(why)
