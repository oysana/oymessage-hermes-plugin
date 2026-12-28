"""Hermes dashboard routes. The dashboard supplies authentication and profile scope."""

import importlib.util
import json
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from hermes_cli.config import read_user_config_raw
from pydantic import ValidationError
from starlette.responses import Response

# Hermes loads dashboard modules by file path, outside their agent plugin package.
# Load siblings from this installation without adding a global sys.path entry.
package_name = f"{__name__}_backend"
spec = importlib.util.spec_from_file_location(package_name, Path(__file__).resolve().parents[1] / "__init__.py")
package = importlib.util.module_from_spec(spec)
sys.modules[package_name] = package
spec.loader.exec_module(package)
service = sys.modules[f"{package_name}.service"]
sources = sys.modules[f"{package_name}.sources"]
store_module = sys.modules[f"{package_name}.store"]
toolset = sys.modules[f"{package_name}.toolset"]
workspace = sys.modules[f"{package_name}.workspace"]
bridge = __import__(f"{package_name}.bridge", fromlist=["install_ingress"])

def require_enabled_profile():
    if not bridge.enabled(read_user_config_raw()):
        raise HTTPException(404, "Plugin not found")


router = APIRouter(dependencies=[Depends(require_enabled_profile)])


def result(handler, *args):
    try:
        return handler(*args)
    except store_module.PanelMissing as exc:
        raise HTTPException(404, "Panel not found") from exc
    except store_module.RevisionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except sources.SourceDenied as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_input=False, include_context=False)[0]["msg"]) from exc
    except sources.SourceUnavailable as exc:
        raise HTTPException(502, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/panels")
def list_panels(model: int = 1, if_none_match: str | None = Header(default=None)):
    """`model=2` asks for the panels with their data, health and the person's part. A tab from before them asks without it."""
    store = service.current_store()
    if model >= 2:
        view = {**service.panels_view(store), "agentTools": toolset.agent_tools(read_user_config_raw())}
    else:
        view = service.old_view(store)
    tag = service.etag(view)
    # The browser keeps the answer and asks again each time, so an unchanged Home costs an empty reply.
    headers = {"ETag": tag, "Cache-Control": "private, no-cache", "Vary": "Authorization"}
    if tag in [item.strip().removeprefix("W/") for item in (if_none_match or "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(json.dumps(view, ensure_ascii=False, allow_nan=False), media_type="application/json", headers=headers)


@router.put("/panels/layout")
def put_layout(body: service.LayoutPut):
    return service.put_layout(body)


@router.put("/panels/{panel_id}/ops")
def put_ops(panel_id: service.PanelId, body: service.OpsPut):
    return result(service.put_ops, panel_id, body)


@router.post("/panels/{panel_id}/refresh")
def refresh_panel(panel_id: service.PanelId):
    return result(service.refresh, panel_id)


@router.post("/panels/{panel_id}/restore")
def restore_panel(panel_id: service.PanelId):
    result(service.restore, panel_id)
    return {"id": panel_id}


@router.delete("/panels")
def delete_panel(id: service.PanelId, forever: bool = False):
    result(service.erase if forever else service.throw, id)
    return {"id": id}


@router.post("/query")
def run_query(body: service.Query):
    return result(service.query, body)


# A tab that still runs the site from before the kinds. Remove these with the release after this one.

@router.put("/panels")
def old_put_panel(body: dict):
    return result(service.old_put, body)


@router.put("/apps")
def old_put_app(body: dict):
    return result(service.old_put, {**body, "kind": "app"})


@router.delete("/apps")
def old_delete_app(id: service.PanelId):
    return delete_panel(id)


@router.get("/apps/{app_id}/state")
def old_get_state(app_id: service.PanelId):
    return result(service.old_state, app_id)


@router.put("/apps/{app_id}/state")
def old_put_state(app_id: service.PanelId, body: service.AppStatePut):
    return result(service.old_put_state, app_id, body)


def space_store():
    home, _ = service.current_profile()
    return workspace.SpaceStore(home)


def setting_store():
    home, _ = service.current_profile()
    return workspace.SettingStore(home)


def artifact_store():
    return workspace.ArtifactStore(*service.current_profile())


def workspace_result(handler, *args):
    try:
        return handler(*args)
    except workspace.RecordMissing as exc:
        raise HTTPException(404, str(exc)) from exc
    except store_module.RevisionConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/spaces")
def list_spaces():
    return space_store().list()


@router.put("/spaces")
def upsert_space(body: workspace.SpaceUpsert):
    return space_store().upsert(body)


@router.get("/spaces/{space_id}")
def get_space(space_id: service.EntityId):
    return workspace_result(space_store().get, space_id)


@router.delete("/spaces/{space_id}")
def delete_space(space_id: service.EntityId):
    return workspace_result(space_store().delete, space_id)


@router.put("/spaces/{space_id}/rooms")
def upsert_room(space_id: service.EntityId, body: workspace.RoomUpsert):
    return workspace_result(space_store().upsert, body, space_id)


@router.get("/spaces/{space_id}/rooms/{room_id}")
def get_room(space_id: service.EntityId, room_id: service.EntityId):
    return workspace_result(space_store().get, room_id, space_id)


@router.delete("/spaces/{space_id}/rooms/{room_id}")
def delete_room(space_id: service.EntityId, room_id: service.EntityId):
    return workspace_result(space_store().delete, room_id, space_id)


@router.put("/spaces/{space_id}/rooms/{room_id}/subrooms")
def upsert_subroom(space_id: service.EntityId, room_id: service.EntityId, body: workspace.SubroomUpsert):
    return workspace_result(space_store().upsert, body, space_id, room_id)


@router.get("/spaces/{space_id}/rooms/{room_id}/subrooms/{subroom_id}")
def get_subroom(space_id: service.EntityId, room_id: service.EntityId, subroom_id: service.EntityId):
    return workspace_result(space_store().get, subroom_id, space_id, room_id)


@router.delete("/spaces/{space_id}/rooms/{room_id}/subrooms/{subroom_id}")
def delete_subroom(space_id: service.EntityId, room_id: service.EntityId, subroom_id: service.EntityId):
    return workspace_result(space_store().delete, subroom_id, space_id, room_id)


@router.post("/spaces/{space_id}/rooms/{room_id}/subrooms/{subroom_id}/move")
def move_subroom(
    space_id: service.EntityId,
    room_id: service.EntityId,
    subroom_id: service.EntityId,
    body: workspace.SubroomMove,
):
    return workspace_result(space_store().move_subroom, subroom_id, space_id, room_id, body)


@router.put("/artifacts")
def upsert_artifact(body: workspace.ArtifactCreate | workspace.ArtifactUpdate):
    return workspace_result(artifact_store().save, body)


@router.get("/artifacts")
def list_artifacts():
    return artifact_store().list()


@router.get("/artifacts/{artifact_id}")
def get_artifact(artifact_id: service.EntityId, version: int | None = Query(default=None, ge=1)):
    return workspace_result(artifact_store().get, artifact_id, version)


@router.get("/artifacts/{artifact_id}/versions")
def list_versions(artifact_id: service.EntityId):
    return {"versions": workspace_result(artifact_store().versions, artifact_id)}


@router.get("/settings")
def get_settings(since: int | None = Query(default=None, ge=0)):
    state = setting_store().get()
    return Response(status_code=204) if state["rev"] == since else state


@router.put("/settings")
def put_settings(body: workspace.SettingsPut):
    return workspace_result(setting_store().put, body)



# Hermes v0.23.4 applies its same-origin boundary before every plugin WS
# router. Opt in at startup to a separate, path-limited browser ingress.
from hermes_cli.web_server import app as _dashboard

bridge.install_ingress(_dashboard, router, read_user_config_raw())
