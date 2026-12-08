"""Hermes Agent entry point for OyMessage."""

import json
from functools import partial

from pydantic import ValidationError

from .pairing import configure_cli
from .present import SCHEMA as PRESENT_SCHEMA, present, prompt_section as present_prompt
from .service import (
    AppStateToolPut, AppUpsert, MiniAppUpsert, PanelDataPut, PanelDelete, PanelUpsert, delete, delete_app, get_app_state, put_app_state,
    put_data, upsert, upsert_app, upsert_miniapp,
)
from .sources import SOURCES, SourceDenied, SourceUnavailable
from .store import PanelMissing, RevisionConflict
from .workspace import ArtifactCreate, ArtifactUpdate, RecordMissing, save_artifact


def invoke(schema, handler, args, **_context):
    try:
        result = handler(schema.model_validate(args))
        return json.dumps(result, ensure_ascii=True, allow_nan=False)
    except ValidationError as exc:
        details = []
        for error in exc.errors(include_input=False, include_context=False)[:4]:
            where = ".".join(str(part) for part in error["loc"])
            details.append(f"{where}: {error['msg']}" if where else error["msg"])
        return json.dumps({"error": "; ".join(details)})
    except PanelMissing:
        return json.dumps({"error": "Panel not found"})
    except (SourceDenied, SourceUnavailable, RecordMissing, RevisionConflict) as exc:
        return json.dumps({"error": str(exc)})
    except ValueError as exc:  # a data panel's snapshot that does not fit its view names the field
        return json.dumps({"error": str(exc)})


def register(ctx):
    ctx.register_cli_command(
        "oymessage", "Manage the OyMessage browser connection", configure_cli,
    )
    tools = [
        ("oy_miniapp_upsert", MiniAppUpsert, upsert_miniapp,
         "Create or replace a Home mini app written in OpenUI: a Card program whose $variables keep its state between "
         "visits and devices, changed by @Set and @Reset buttons. It is pinned to Home and opens full screen. "
         "Read oy-panels first. Choose a short id (tip-calc); a retry with it replaces the app."),
        ("oy_app_upsert", AppUpsert, upsert_app,
         "Create or publish a new version of a self-contained HTML Home mini app. Prefer oy_miniapp_upsert; use HTML only "
         "when OpenUI cannot express the app."),
        ("oy_app_delete", PanelDelete, delete_app, "Delete a Home mini app by ID."),
        ("oy_app_state_get", PanelDelete, get_app_state, "Read a Home mini app's saved state and its current rev."),
        ("oy_app_state_put", AppStateToolPut, put_app_state,
         "Replace a Home mini app's saved state (JSON, at most 64 KiB). Pass the rev from oy_app_state_get; the app's HTML is unchanged."),
        ("oy_panel_upsert", PanelUpsert, upsert,
         "Create a Home panel or replace it by ID. Write it as an OpenUI program (kind genui, see oy-panels). "
         "A new panel is pinned to Home and stays until the person unpins it. For a new panel choose a short id "
         "that names it (weather-astana): a retry with that id replaces the panel, and a call without an id always "
         "adds a new one."),
        ("oy_panel_delete", PanelDelete, delete, "Delete a Home panel by ID."),
        ("oy_panel_data_put", PanelDataPut, put_data,
         "Store fresh data for an existing Home panel. For a data panel, data is a whole new view."),
        ("oy_artifact_create", ArtifactCreate, save_artifact, "Create a versioned OyMessage document or page."),
        ("oy_artifact_update", ArtifactUpdate, save_artifact, "Save a new version of an existing artifact."),
    ]
    # Source IDs on the wire use dots. Model function names use underscores.
    tools.extend((source.replace(".", "_"), *definition) for source, definition in SOURCES.items())
    for name, schema, handler, description in tools:
        ctx.register_tool(
            name=name,
            toolset="oymessage",
            schema={"name": name, "description": description, "parameters": schema.model_json_schema()},
            handler=partial(invoke, schema, handler),
        )
    ctx.register_tool(name="oy_present", toolset="oymessage", schema=PRESENT_SCHEMA, handler=present)
    register_hook = getattr(ctx, "register_hook", None)
    if register_hook is not None:
        from .push import on_human_input, on_turn_end

        # Observers: a paired browser that is not looking gets a push when a turn ends or waits for the person.
        for hook, callback in (("post_llm_call", on_turn_end), ("on_human_input_request", on_human_input)):
            try:
                register_hook(hook, callback)
            except (TypeError, ValueError):
                pass  # An older Hermes without this hook simply sends no push for it.
    add_prompt_section = getattr(ctx, "register_system_prompt_section", None)
    if add_prompt_section is None:
        return  # An older Hermes has no prompt sections; the tools above still work, and oy_present carries its rules.
    add_prompt_section(
        "oymessage",
        "OyMessage Home holds pinned panels and mini apps that stay until the person unpins them. Read oy-panels "
        "before creating, updating or scheduling a Home panel or mini app. "
        "Read oy-artifacts before creating or updating documents or pages. "
        "Only the host can present approvals, payments, sign-in and secret prompts.",
    )
    try:
        # Rendered per session: the card contract reaches only sessions whose client declared itself as OyMessage.
        add_prompt_section("oymessage.present", present_prompt)
    except (TypeError, ValueError):
        pass  # A Hermes whose sections are plain strings cannot tell clients apart; the tool description still teaches.
