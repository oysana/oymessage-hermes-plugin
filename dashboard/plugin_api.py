"""Hermes dashboard routes. The dashboard supplies authentication and profile scope."""

import importlib.util
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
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
workspace = sys.modules[f"{package_name}.workspace"]
bridge = __import__(f"{package_name}.bridge", fromlist=["install_ingress"])

def require_enabled_profile():
    if not bridge.enabled(read_user_config_raw()):
        raise HTTPException(404, "Plugin not found")


router = APIRouter(dependencies=[Depends(require_enabled_profile)])


@router.get("/panels")
def list_panels():
    return service.current_store().list()


@router.put("/panels")
def upsert_panel(body: service.PanelUpsert):
    try:
        return service.upsert(body)
    except store_module.RevisionConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.put("/panels/layout")
def put_layout(body: service.LayoutPut):
    return service.put_layout(body)


@router.delete("/panels")
def delete_panel(id: service.PanelId):
    try:
        return service.delete(service.PanelDelete(id=id))
    except store_module.PanelMissing as exc:
        raise HTTPException(404, "Panel not found") from exc


@router.post("/query")
def run_query(body: service.Query):
    try:
        return service.query(body)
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


def app_result(handler, *args):
    try:
        return handler(*args)
    except store_module.PanelMissing as exc:
        raise HTTPException(404, "Mini app or version not found") from exc
    except store_module.RevisionConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/apps")
def list_apps():
    return service.current_store().list_apps()


@router.put("/apps")
def upsert_app(body: service.AppUpsert):
    return app_result(service.upsert_app, body)


@router.delete("/apps")
def delete_app(id: service.PanelId):
    return app_result(service.delete_app, service.PanelDelete(id=id))


@router.get("/apps/{app_id}")
def get_app(app_id: service.PanelId, version: int | None = Query(default=None, ge=1)):
    return app_result(service.current_store().get_app, app_id, version)


@router.get("/apps/{app_id}/versions")
def list_app_versions(app_id: service.PanelId):
    versions = app_result(service.current_store().app_versions, app_id)
    return {"versions": [
        {**{key: value for key, value in panel.items() if key != "appBundle"}, "version": panel["appBundle"]["version"]}
        for panel in versions
    ]}


@router.get("/apps/{app_id}/state")
def get_app_state(app_id: service.PanelId, rev: int | None = Query(default=None, ge=1)):
    return app_result(service.current_store().get_app_state, app_id, rev)


@router.put("/apps/{app_id}/state")
def put_app_state(app_id: service.PanelId, body: service.AppStatePut):
    return app_result(service.current_store().put_app_state, app_id, body)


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
