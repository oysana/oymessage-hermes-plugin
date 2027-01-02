"""Whether the agent has the OyMessage tools in the chats this app starts.

A saved tool list, or a switched off toolset, takes them away while the plugin stays on. Then nothing the prompt says about
cards and panels can work, and only the person can put the tools back."""

import re

TOOLSET = "oymessage"
LIST = "cli"  # Hermes gives a chat made by a client of its own server the tools of this list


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


def agent_tools(config) -> str:
    """on, left_out (the saved list was made without them) or disabled (agent.disabled_toolsets)."""
    if TOOLSET in names((config.get("agent") or {}).get("disabled_toolsets")):
        return "disabled"
    offered = names((config.get("known_plugin_toolsets") or {}).get(LIST))
    chosen = names((config.get("platform_toolsets") or {}).get(LIST))
    return "left_out" if TOOLSET in offered and TOOLSET not in chosen else "on"


def names(value) -> set:
    """`hermes config set` saves a list as its text."""
    if isinstance(value, str):
        return set(re.findall(r"[\w.:-]+", value))
    return {str(item) for item in value} if isinstance(value, list) else set()


def missing() -> bool:
    try:
        from hermes_cli.config import read_user_config_raw

        return agent_tools(read_user_config_raw()) != "on"
    except Exception:
        return False
