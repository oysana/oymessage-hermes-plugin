"""Shared boundary for agent tool calls and the authenticated dashboard router.

The actor of an operation is set here, by the entry it came through, never by the caller."""

import hashlib
import json
import logging
import threading
from contextvars import copy_context
from datetime import date
from uuid import uuid4

from pydantic import Field, JsonValue, ValidationError, field_validator, model_validator

from . import panel_model, sources
from .openui import panel_doubt
from .panel_jobs import HermesJobs, health, utc
from .panel_schema import (
    DATA_SHAPES, KINDS, Day, EntityId, PanelId, PanelUpsert, Sent, Text, Tile, check_data, place_args,
)
from .sources import Args, PANEL_DATA_SOURCE, SOURCE_IDS, SOURCES, SourceDenied, SourceUnavailable
from .store import BIN_DAYS, PanelMissing, PanelStore, now

log = logging.getLogger(__name__)
WIRE_APPLIED = 500  # as many ids as one call may bring, so a browser never counts a confirmed tap twice
RETRY_SECONDS = 300
READ_DAYS = 60


def current_profile():
    from hermes_cli.profiles import current_profile_name
    from hermes_constants import get_hermes_home

    return get_hermes_home(), current_profile_name("default")


def current_store():
    home, profile = current_profile()
    return PanelStore(home, profile, HermesJobs(home))


def today():
    try:
        from hermes_time import now as local_now
    except ImportError:
        return date.today().isoformat()
    return local_now().date().isoformat()


# ---- live data: the plugin reads it, no model turn ----

def live_args(store, panel):
    if panel["kind"] == "weather":
        chosen = store.mine(panel["id"]).read()["prefs"].get("place") or {}
        return place_args(chosen.get("value") or panel["spec"]["place"])
    return panel["source"]["args"]


def refresh_live(store, panel):
    args = live_args(store, panel)
    name = panel["source"]["name"]
    try:
        if panel["kind"] == "weather":
            data = sources.forecast(sources.WeatherArgs.model_validate(args))
        else:
            schema, read, _ = SOURCES[name]
            data = read(schema.model_validate(args))
            if panel["kind"] == "facts":
                data = check_data("facts", data)
    except (SourceUnavailable, SourceDenied, ValueError) as exc:
        log.info("OyMessage panel %s: %s", panel["id"], exc)
        reason = {SourceUnavailable: "source_unavailable", SourceDenied: "source_denied"}.get(type(exc), "source_shape")
        return store.put_failure(panel["id"], reason, args)
    return store.put_data(panel["id"], lambda _panel: data, args)


def _run_for(run, args):
    """What is known about the place or address the panel asks for now. Data for another one is not its data."""
    run = dict(run or {})
    if run.get("of") != args:
        run = {key: run[key] for key in ("triedAt", "reason", "triedOf") if key in run}
    if run.get("triedOf") != args:
        run = {key: value for key, value in run.items() if key not in ("triedAt", "reason")}
    return run


def _due(panel, run):
    moment = now()
    if run.get("triedAt", "") > panel_model.plus(moment, seconds=-RETRY_SECONDS):
        return False
    return "freshAt" not in run or panel_model.plus(run["freshAt"], seconds=panel["source"]["everySec"]) <= moment


_reading = set()
_reading_lock = threading.Lock()


def in_background(key, work):
    """Once per key at a time, in the caller's profile."""
    with _reading_lock:
        if key in _reading:
            return
        _reading.add(key)

    def run():
        try:
            work()
        except PanelMissing:
            pass
        except Exception:
            log.warning("OyMessage could not refresh %s", key[-1], exc_info=True)
        finally:
            with _reading_lock:
                _reading.discard(key)

    threading.Thread(target=copy_context().run, args=(run,), name="oymessage-live", daemon=True).start()


# ---- what the browser reads ----

def panels_view(store):
    """Every panel with its four parts. Nothing here depends on the clock, so an unchanged Home has one answer."""
    store.sweep()
    state = store.read()
    shown = [panel for panel in state["panels"].values() if panel["id"] not in state["bin"]]
    jobs = (store.jobs.all() if store.jobs else None) if any(panel["source"]["type"] == "agent" for panel in shown) else None
    return {
        "model": 2, "rev": state["rev"],
        "panels": [_panel_view(store, panel, state["runs"].get(panel["id"]), (jobs or {}).get(panel["id"])) for panel in shown],
        "layout": state["layout"],
        "bin": [{**{key: state["panels"][panel_id][key] for key in ("id", "kind", "title", "icon")}, **thrown,
                 "until": panel_model.plus(thrown["at"], days=BIN_DAYS)} for panel_id, thrown in state["bin"].items()],
        "broken": [{"id": panel_id, "title": item["panel"].get("title") if isinstance(item["panel"], dict) else None}
                   for panel_id, item in state["broken"].items()],
    }


def _panel_view(store, panel, run, job):
    mine = store.mine(panel["id"]).read()
    run = run or {}
    schedule = {}
    if panel["source"]["type"] == "live":
        run = _run_for(run, live_args(store, panel))
        if _due(panel, run):
            in_background((str(store.file), panel["id"]), lambda: refresh_live(store, panel))
        if "freshAt" in run:
            schedule = {"lastAt": run["freshAt"], "nextAt": panel_model.plus(run["freshAt"], seconds=panel["source"]["everySec"])}
    elif job:
        schedule = {"lastAt": utc(job.get("last_run_at")), "nextAt": utc(job.get("next_run_at"))}
    return {
        **panel, "agent": store.profile, "data": run.get("data"), "health": health(panel, run, job),
        "schedule": {key: value for key, value in schedule.items() if value},
        "mine": {**mine, "applied": mine["applied"][-WIRE_APPLIED:]},
    }


def etag(view):
    return '"' + hashlib.sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()[:32] + '"'


# ---- what the browser changes ----

class OpsPut(Sent):
    ops: list[JsonValue] = Field(max_length=WIRE_APPLIED)


class LayoutItem(Args):
    id: PanelId
    order: float | None = Field(default=None, allow_inf_nan=False)
    size: Tile | None = None
    pinned: bool | None = None


class LayoutPut(Args):
    items: list[LayoutItem] = Field(max_length=500)


def put_ops(panel_id, args):
    mine, refused = current_store().put_ops(panel_id, args.ops, "person")
    return {"mine": {**mine, "applied": mine["applied"][-WIRE_APPLIED:]}, "refused": refused}


def put_layout(args):
    return current_store().put_layout([item.model_dump(exclude_none=True) for item in args.items])


def refresh(panel_id):
    """The person asked for fresh data. A live source answers now; an agent's job runs at the next tick."""
    store = current_store()
    panel, _ = store.get(panel_id)
    asked = True
    if panel["source"]["type"] == "live":
        refresh_live(store, panel)
    elif panel["source"]["type"] == "agent":
        asked = store.jobs.run_soon(panel) if store.jobs else False
    else:
        asked = False
    view = next((item for item in panels_view(store)["panels"] if item["id"] == panel_id), None)
    if view is None:
        raise PanelMissing(panel_id)
    return {"asked": asked, "panel": view}


def throw(panel_id):
    current_store().throw(panel_id, "person")


def restore(panel_id):
    current_store().restore(panel_id)


def erase(panel_id):
    current_store().erase(panel_id)


# ---- the agent's tools ----

class PanelRef(Sent):
    id: PanelId


class NoArgs(Sent):
    pass


class PanelRead(PanelRef):
    since: Day | None = Field(default=None, description=f"First day of history to return. The last {READ_DAYS} days when left out.")
    version: int | None = Field(default=None, ge=1, description="An earlier version of the panel instead of the current one.")


class PanelDataPut(PanelRef):
    data: JsonValue = Field(default=None, description="By kind. " + " ".join(f"{kind}: {shape}." for kind, shape in DATA_SHAPES.items()))
    failed: Text(160) | None = Field(default=None, description="Instead of data, when it could not be brought: the reason, in the person's language.")

    @model_validator(mode="after")
    def check_one(self):
        if (self.data is None) == (self.failed is None):
            raise ValueError("send data, or failed with the reason")
        return self


class PanelLog(PanelRef):
    ops: list[dict[str, JsonValue]] = Field(min_length=1, max_length=100, description=(
        'What the person told you they did. {"op": "count", "item", "by": 1} a habit. {"op": "mark", "mark": "done", "item", "on": true} a checklist, '
        'plan or project row. {"op": "entry", "entry": {"type": "measure", "item", "value"}} a tracker; {"type": "spend", "item", "amountMinor"} a budget '
        '(4 500 ₸ is 450000); {"type": "own", "title"} a row of their own; {"type": "note", "text"}. {"op": "amend", "target", "entry"} and '
        '{"op": "drop", "target"} correct an entry you logged. {"op": "var", "name": "$x", "value"} a program. Add "day": "2026-12-25" for another day.'))


def _held(mine):
    days = {day for counts in mine["counts"].values() for day, count in counts.items() if count}
    days |= {row["day"] for row in mine["entries"].values() if "dropped" not in row}
    marks = sum(1 for cells in mine["marks"].values() for cell in cells.values() if cell["value"])
    return {key: value for key, value in (("days", len(days)), ("marks", marks), ("values", len(mine["vars"]))) if value}


def list_panels(_args):
    store = current_store()
    view = panels_view(store)
    thrown = {item["id"]: item for item in view["bin"]}
    panels = [{"id": panel["id"], "kind": panel["kind"], "title": store.title(panel), "history": _held(panel["mine"]),
               "health": panel["health"]["kind"], "updatedAt": panel["updatedAt"]} for panel in view["panels"]]
    return {"panels": panels, "bin": [{key: item[key] for key in ("id", "kind", "title", "by", "until")} for item in thrown.values()]}


def read_panel(args):
    store = current_store()
    if args.version is not None:
        for panel in store.versions(args.id):
            if panel["version"] == args.version:
                return panel
        raise PanelMissing(args.id)
    store.get(args.id)
    panel = next((item for item in panels_view(store)["panels"] if item["id"] == args.id), None)
    if panel is None:
        return {"id": args.id, "inBin": True, "note": "Only the person takes a panel out of the bin, or oy_panel_upsert with this id"}
    mine = panel["mine"]
    since = args.since or panel_model.plus(now(), days=-READ_DAYS)[:10]
    recent = {
        "counts": {item: {day: count for day, count in days.items() if day >= since} for item, days in mine["counts"].items()},
        "marks": {mark: [item for item, cell in cells.items() if cell["value"]] for mark, cells in mine["marks"].items()},
        "entries": {key: {"day": row["day"], "by": row["actor"], **row["entry"]} for key, row in mine["entries"].items()
                    if "dropped" not in row and (row["day"] >= since or row["entry"]["type"] in ("own", "note"))},
        "settings": {name: cell["value"] for name, cell in mine["prefs"].items()},
        "values": {name: cell["value"] for name, cell in mine["vars"].items()},
    }
    return {**{key: value for key, value in panel.items() if key not in ("mine", "rev", "agent")},
            "history": _held(mine), "since": since, "person": {key: value for key, value in recent.items() if value}}


def upsert(args):
    store = current_store()
    panel, restored = store.upsert(
        args.record(), data=args.data, retire=args.retire, carry=[move.model_dump(by_alias=True) for move in args.carry], pin=args.pin, tile=args.tile,
    )
    answer = {"ok": True, "id": panel["id"], "kind": panel["kind"], "title": panel["title"], "version": panel["version"]}
    if restored:
        answer["note"] = "It was in the bin and is back on Home with its history"
    if panel["kind"] == "program" and (doubt := panel_doubt(panel["spec"]["program"])):
        answer["warning"] = f"Saved, but a part of it may not draw. {doubt}"
    source = panel["source"]["type"]
    run = store.get(panel["id"])[1]
    if source == "live":
        run = refresh_live(store, panel)
        if run.get("triedAt", "") > run.get("freshAt", ""):
            answer["warning"] = f"The source could not be read now ({run['reason']}). OyMessage tries again by itself"
    elif source == "agent" and not (store.jobs and store.jobs.available()):
        answer["warning"] = "This Hermes has no schedules OyMessage can make, so nothing will refresh the panel. Tell the person"
    elif source == "agent" and not (run and "data" in run):
        answer["next"] = f"The panel is empty until {store.jobs.following(panel['source']['cron']) or 'the first run'}. Get the data now and call oy_panel_data_put with it"
    return answer


def put_data(args):
    store = current_store()
    if args.failed:
        store.put_failure(args.id, args.failed)
        return {"ok": True, "id": args.id, "kept": "The panel keeps its last good data and says it could not refresh"}
    run = store.put_data(args.id, lambda panel: check_data(panel["kind"], args.data))
    return {"ok": True, "id": args.id, "freshAt": run["freshAt"], "staleAfter": run["staleAfter"]}


REFUSALS = {
    "not_for_this_kind": "this kind of panel has no such op",
    "agent_may_only_add": "only the person takes back what they did. Tell them one tap in the panel does it",
    "unknown_target": "no such entry; oy_panel_read lists them",
}


def log_ops(args):
    """An agent may leave out the id and the time; it says the day when it is not today."""
    moment = now()
    ops = [{"id": f"log-{uuid4()}", "at": moment, "day": today(), **op} for op in args.ops]
    mine, refused = current_store().put_ops(args.id, ops, "agent")
    answer = {"ok": not refused, "logged": [op["id"] for op in ops if op["id"] not in {item["id"] for item in refused}]}
    if refused:
        answer["refused"] = [{"op": next((op.get("op") for op in ops if op["id"] == item["id"]), None), "why": item.get("detail") or REFUSALS[item["why"]]} for item in refused]
    return {**answer, "history": _held(mine)}


def delete(args):
    current_store().throw(args.id, "agent")
    return {"ok": True, "id": args.id, "bin": f"Off Home. The person can bring it back for {BIN_DAYS} days, with its history"}


# ---- a tab that still runs the site from before the kinds; remove with the release after this one ----

class AppStatePut(Args):
    state: JsonValue
    rev: int = Field(ge=1)

    @field_validator("state")
    @classmethod
    def check_size(cls, value):
        try:
            size = len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError("Mini app state must be valid UTF-8 JSON") from exc
        if size > 64 * 1024:
            raise ValueError("Mini app state exceeds 64 KiB")
        return value


def old_view(store):
    view = panels_view(store)
    return {"rev": view["rev"] + sum(panel["mine"]["rev"] for panel in view["panels"]), "layout": view["layout"],
            "panels": [_old_panel(panel) for panel in view["panels"]]}


def _old_panel(panel):
    title = (panel["mine"]["prefs"].get("title") or {}).get("value") or panel["title"]
    base = {key: panel[key] for key in ("id", "icon", "agent", "createdAt", "updatedAt")}
    base |= {"title": title, "size": "M", "refresh": {"onOpen": True}, "rev": panel["rev"] + panel["mine"]["rev"], "grants": panel["spec"].get("grants", [])}
    if panel["kind"] == "program":
        return {**base, "kind": "genui", "program": panel["spec"]["program"], **({"miniapp": True} if panel["spec"].get("miniapp") else {})}
    if panel["kind"] == "app":
        return {**base, "kind": "app", "appBundle": {"html": panel["spec"]["html"], "version": panel["version"]}}
    if panel["kind"] == "facts" and (panel["data"] or {}).get("view"):
        return {**base, "kind": "data", "grants": [PANEL_DATA_SOURCE], "view": panel["data"]["view"]}
    return {**base, "kind": "genui", "program": 'root = Card([TextContent("Обновите страницу, чтобы увидеть эту панель · Reload the page to see this panel")])'}


def old_put(body):
    """The old site sends a whole panel to rename it or to undo a deletion. Its copy of the program may be weeks old, so
    only the title is taken."""
    store = current_store()
    panel_id = body.get("id")
    state = store.read()
    if panel_id in state["panels"]:
        store.restore(panel_id)
        title = body.get("title")
        if isinstance(title, str) and title.strip() and title.strip() != store.title(state["panels"][panel_id]):
            op = {"op": "pref", "name": "title", "value": title, "id": f"old-{uuid4()}", "at": now(), "day": today()}
            store.put_ops(panel_id, [op], "person")
    else:
        panel_id = upsert(PanelUpsert.model_validate({"id": f"pn-{uuid4()}", **body}))["id"]
    return next(panel for panel in old_view(store)["panels"] if panel["id"] == panel_id)


def old_state(panel_id):
    store = current_store()
    kind = store.get(panel_id)[0]["kind"]
    if kind not in ("program", "app"):
        raise PanelMissing(panel_id)
    held = {name: cell["value"] for name, cell in store.mine(panel_id).read()["vars"].items()}
    bare = held.pop("", None)
    return {"state": bare if bare is not None else held or None}


def old_put_state(panel_id, args):
    before = old_state(panel_id)["state"]
    store = current_store()

    def cells(value):
        return value if isinstance(value, dict) else {} if value is None else {"": value}

    had, has = cells(before), cells(args.state)
    changed = {name: value for name, value in has.items() if name not in had or json.dumps(had[name]) != json.dumps(value)}
    if store.get(panel_id)[0]["kind"] == "app":  # a page drops its own keys; a program never does
        changed |= {name: None for name, value in had.items() if name not in has and value is not None}
    store.put_ops(panel_id, [{"op": "var", "name": name, "value": value, "id": f"old-{uuid4()}", "at": now(), "day": today()}
                             for name, value in changed.items()], "person")
    return old_state(panel_id)


# ---- read-only queries of programs and pages ----

class Query(Args):
    source: str = Field(max_length=128)
    args: dict[str, JsonValue]
    panelId: PanelId | None = None
    appRev: int | None = Field(default=None, ge=1)


def query(request):
    if request.source not in SOURCE_IDS:
        raise SourceDenied("Source is outside the OyMessage allowlist")

    run = None
    if request.panelId is not None:
        panel, run = current_store().get(request.panelId)
        if request.source not in panel["spec"].get("grants", [PANEL_DATA_SOURCE]):
            raise SourceDenied("Source is outside the panel's grants")

    if request.source == PANEL_DATA_SOURCE:
        Args.model_validate(request.args)
        if request.panelId is None:
            raise SourceDenied("oy.panel_data requires a panelId")
        data = (run or {}).get("data")
        return data["view"] if panel["kind"] == "facts" and data else data

    schema, handler, _ = SOURCES[request.source]
    return handler(schema.model_validate(request.args))
