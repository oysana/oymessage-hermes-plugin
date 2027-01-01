"""Hermes Agent entry point for OyMessage."""

import json
from functools import partial
from inspect import signature

from pydantic import ValidationError

from .channel_tools import register_channels
from .toolset import LIST
from .chat_command import register_chat_command
from .pairing import configure_cli
from .present import SCHEMA as PRESENT_SCHEMA, present, prompt_section as present_prompt
from .delivery import on_llm_call
from .panel_prompt import prompt_section as panel_prompt
from .panel_schema import KINDS, PanelUpsert, reason
from .service import (
    NoArgs, PanelDataPut, PanelLog, PanelRead, PanelRef, delete, list_panels, log_ops, put_data, read_panel, upsert,
)
from .sources import SOURCES, SourceUnavailable
from .store import PanelMissing
from .workspace import ArtifactCreate, ArtifactUpdate, RecordMissing, save_artifact


def invoke(schema, handler, args, **_context):
    try:
        return json.dumps(handler(schema.model_validate(args)), ensure_ascii=False, allow_nan=False)
    except ValidationError as exc:
        return json.dumps({"error": reason(exc)}, ensure_ascii=False)
    except PanelMissing as exc:
        return json.dumps({"error": f"There is no panel {str(exc)!r}. oy_panel_list names the ones that exist"}, ensure_ascii=False)
    except (SourceUnavailable, RecordMissing, ValueError) as exc:  # each says what to fix
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


def parameters(schema):
    """The arguments of a tool. The object is left open, because Hermes refuses an unknown name in a closed one before the
    plugin sees it, and a session from before the kinds still sends the old names. Our own check refuses the others."""
    return {key: value for key, value in schema.model_json_schema().items() if key != "additionalProperties"}


def register(ctx):
    ctx.register_cli_command(
        "oymessage", "Manage the OyMessage browser connection", configure_cli,
    )
    register_chat_command(ctx)
    tools = [
        ("oy_panel_list", NoArgs, list_panels,
         "List the panels on the person's Home (Главная), with how much history each holds. Call it before you make a panel: change the one that exists."),
        ("oy_panel_read", PanelRead, read_panel,
         "Read one Home panel: its data and what the person did in it. Also its spec, and how fresh the data are."),
        ("oy_panel_upsert", PanelUpsert, upsert,
         "Make or change a panel on Home (Главная): habit, list, budget, tracker. {id, kind, title, spec, data?, source?}. It lives for months and keeps "
         f"what the person does in it. kind is one of {', '.join(KINDS)}. "
         'A habit: {"id": "water", "kind": "habit", "title": "Вода", "spec": {"items": [{"id": "water", "title": "Вода", "goal": 8}]}}. '
         "tool_describe has the spec of every kind."),
        ("oy_panel_data_put", PanelDataPut, put_data,
         "Put fresh data in a Home panel: brief, project, facts, program or app. It replaces the last data and never touches what the person did."),
        ("oy_panel_log", PanelLog, log_ops,
         "Log in a Home panel what the person did: water, an expense, a weight, a finished row. Use it when they tell you."),
        ("oy_panel_delete", PanelRef, delete,
         "Delete a panel from Home, when the person asks. It stays in the bin for 30 days with its history."),
        ("oy_artifact_create", ArtifactCreate, save_artifact, "Create a document or a web page the person opens in OyMessage. Every change is kept as a version."),
        ("oy_artifact_update", ArtifactUpdate, save_artifact, "Change a document or a page by its id. The versions before it are kept."),
    ]
    # Source IDs on the wire use dots. Model function names use underscores.
    tools.extend((source.replace(".", "_"), *definition) for source, definition in SOURCES.items())
    register_tool = ctx.register_tool
    if "default_platforms" in signature(register_tool).parameters:
        register_tool = partial(register_tool, default_platforms=(LIST, "cron"))
    for name, schema, handler, description in tools:
        register_tool(
            name=name,
            toolset="oymessage",
            schema={"name": name, "description": description, "parameters": parameters(schema)},
            handler=partial(invoke, schema, handler),
        )
    show = present
    middleware = getattr(ctx, "register_middleware", None)
    if middleware is not None and getattr(ctx, "register_hook", None) is not None:
        owned = frozenset(name for name, *_ in tools) | {"oy_present"}
        try:
            show = register_channels(ctx, owned)
        except (TypeError, ValueError):
            pass  # Some legacy plugin contexts reject middleware registration.
    register_tool(name="oy_present", toolset="oymessage", schema=PRESENT_SCHEMA, handler=show)
    register_hook = getattr(ctx, "register_hook", None)
    if register_hook is not None:
        from .push import on_human_input, on_turn_end

        # A paired browser that is not looking gets a push when a turn ends or waits for the person.
        for hook, callback in (("post_llm_call", on_turn_end), ("on_human_input_request", on_human_input), ("pre_llm_call", on_llm_call)):
            try:
                register_hook(hook, callback)
            except (TypeError, ValueError):
                pass  # An older Hermes without this hook works without what the callback adds.
    add_prompt_section = getattr(ctx, "register_system_prompt_section", None)
    if add_prompt_section is None:
        return  # An older Hermes has no prompt sections; the tools above still work, and oy_present carries its rules.
    try:
        # Rendered per session: these contracts reach only sessions whose client declared itself as OyMessage.
        add_prompt_section("oymessage.present", present_prompt)
        add_prompt_section("oymessage.panels", panel_prompt)
    except (TypeError, ValueError):
        pass  # A Hermes whose sections are plain strings cannot tell clients apart; the tool descriptions still teach.
