"""Hermes dashboard routes. The dashboard supplies authentication and profile scope."""

import importlib.util
import json
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from hermes_cli.config import read_user_config_raw
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.responses import Response

# Hermes loads dashboard modules by file path, outside their agent plugin package.
# Load siblings from this installation without adding a global sys.path entry.
package_name = f"{__name__}_backend"
spec = importlib.util.spec_from_file_location(package_name, Path(__file__).resolve().parents[1] / "__init__.py")
package = importlib.util.module_from_spec(spec)
sys.modules[package_name] = package
spec.loader.exec_module(package)
service = sys.modules[f"{package_name}.service"]
roles = sys.modules[f"{package_name}.roles"]
sources = sys.modules[f"{package_name}.sources"]
store_module = sys.modules[f"{package_name}.store"]
toolset = sys.modules[f"{package_name}.toolset"]
workspace = sys.modules[f"{package_name}.workspace"]
push = sys.modules.get(f"{package_name}.push") or importlib.import_module(f"{package_name}.push")


enabled = toolset.enabled


def require_enabled_profile():
    if not enabled(read_user_config_raw()):
        raise HTTPException(404, "Plugin not found")


router = APIRouter(dependencies=[Depends(require_enabled_profile)])

if push.AVAILABLE:
    push.start(service.current_profile()[0])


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
def list_panels(if_none_match: str | None = Header(default=None)):
    """The panels with their data, health and the person's part."""
    store = service.current_store()
    view = {**service.panels_view(store), "agentTools": toolset.agent_tools(read_user_config_raw())}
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


class RolesPut(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    oy: str


@router.get("/roles")
def get_roles():
    return roles.holders()


@router.put("/roles")
def put_roles(body: RolesPut):
    """The person's own act. No agent tool calls it."""
    try:
        return roles.assign("oy", body.oy)
    except roles.ProfileMissing as exc:
        raise HTTPException(404, "Profile not found") from exc


@router.post("/query")
def run_query(body: service.Query):
    return result(service.query, body)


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


# Web Push: one subscription per signed-in Hermes user and browser. The browser id comes from the page's
# localStorage and is not a secret; the owner comes from Hermes' own sign-in session.

class PushSubscription(BaseModel):
    browser: str
    endpoint: str
    keys: dict
    lang: str = "ru"


class PushPresence(BaseModel):
    browser: str
    visible: bool


class PushTest(BaseModel):
    browser: str


def push_hub():
    engine = push.current()
    if engine is None or not push.AVAILABLE:
        raise HTTPException(404, "Push is not available")
    return engine


def request_owner(request: Request):
    session = getattr(request.state, "session", None)
    if session is None:
        return push.LOCAL_OWNER
    return push.owner_key(getattr(session, "provider", ""), getattr(session, "user_id", ""))


def request_device(request: Request, browser: str):
    try:
        return push.device_id(request_owner(request), browser)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/push")
def get_push(request: Request, browser: str = Query(min_length=1)):
    engine = push_hub()
    device = request_device(request, browser)
    return JSONResponse(
        {"publicKey": engine.store.vapid().public_key, "subscribed": engine.store.subscribed(device)},
        headers={"Cache-Control": "no-store"},
    )


@router.put("/push")
def put_push(request: Request, body: PushSubscription):
    engine = push_hub()
    device = request_device(request, body.browser)
    try:
        subscription = push.parse_subscription(body.model_dump())
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "Not a browser push subscription") from exc
    owner = request_owner(request)
    engine.store.subscribe(device, subscription, owner=owner, browser=body.browser)
    return Response(status_code=204)


@router.delete("/push")
def delete_push(request: Request, browser: str = Query(min_length=1)):
    engine = push_hub()
    device = request_device(request, browser)
    engine.store.drop({device})
    engine.clear_presence(device)
    return Response(status_code=204)


@router.put("/push/presence")
def put_presence(request: Request, body: PushPresence):
    engine = push_hub()
    device = request_device(request, body.browser)
    engine.set_presence(device, body.visible)
    return Response(status_code=204)


@router.post("/push/test")
def post_push_test(request: Request, body: PushTest):
    engine = push_hub()
    device = request_device(request, body.browser)
    status = engine.send_test(device)
    if status is None:
        raise HTTPException(404, "This browser is not subscribed")
    return {"status": status}
