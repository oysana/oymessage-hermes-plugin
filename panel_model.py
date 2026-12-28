"""What happens to a person's part of a Home panel, and what an agent's new version may do to it.

Pure functions. The app runs the same reducer in TypeScript; tests/panel-vectors.json holds both to one answer."""

import re
from datetime import datetime, timedelta, timezone

APPLIED = 2000
SNAPSHOT_HOURS = 48  # how long a snapshot nobody scheduled counts as fresh
VARIABLE = re.compile(r"^(\$[A-Za-z_]\w*)\s*=", re.MULTILINE | re.ASCII)

ROWS = ("mark", "entry", "amend", "drop", "pref")
USES = {
    "habit": ("count", "pref"), "checklist": ROWS, "plan": ROWS,
    "tracker": ("entry", "amend", "drop", "pref"), "countdown": ("pref",), "budget": ("entry", "amend", "drop", "pref"),
    "weather": ("pref",), "brief": ("mark", "pref"), "project": ROWS, "facts": ("pref",),
    "program": ("var", "pref"), "app": ("var", "pref"),
}


def empty_mine():
    return {"v": 1, "rev": 0, "counts": {}, "marks": {}, "entries": {}, "prefs": {}, "vars": {}, "applied": []}


def _allowed(mine, op, actor):
    """An agent logs what the person said. It adds, and corrects only what it wrote itself."""
    if actor == "person":
        return True
    name = op["op"]
    if name == "count":
        return op["by"] > 0
    if name == "mark":
        return op["on"] or mine["marks"].get(op["mark"], {}).get(op["item"], {}).get("actor") != "person"
    if name in ("amend", "drop"):
        return mine["entries"].get(op["target"], {}).get("actor") == "agent"
    if name == "var":
        return op["name"] not in mine["vars"] or mine["vars"][op["name"]]["actor"] == "agent"
    return name == "entry"


def apply(mine, kind, op, actor, now):
    """(new mine, None), or (the same mine, why it was refused). A repeated op changes nothing; the later tap wins for
    marks, prefs and vars, whatever order they arrive in."""
    if op["op"] not in USES[kind]:
        return mine, "not_for_this_kind"
    if op["id"] in mine["applied"] or op["id"] in mine["entries"]:
        return mine, None
    if not _allowed(mine, op, actor):
        return mine, "agent_may_only_add"
    at = min(op["at"], now)  # a device clock that runs ahead wins nothing
    cell = {"at": at, "actor": actor}
    new = {**mine, "rev": mine["rev"] + 1, "applied": [*mine["applied"], op["id"]][-APPLIED:]}

    def later(old):
        return old is None or at >= old["at"]

    name = op["op"]
    if name == "count":
        days = mine["counts"].get(op["item"], {})
        new["counts"] = {**mine["counts"], op["item"]: {**days, op["day"]: max(0, days.get(op["day"], 0) + op["by"])}}
    elif name == "mark":
        marks = mine["marks"].get(op["mark"], {})
        old = marks.get(op["item"])
        told_again = actor == "agent" and old is not None and old["value"] == op["on"]  # whose tick it is does not change
        if later(old) and not told_again:
            new["marks"] = {**mine["marks"], op["mark"]: {**marks, op["item"]: {"value": op["on"], **cell}}}
    elif name == "entry":
        new["entries"] = {**mine["entries"], op["id"]: {"day": op["day"], **cell, "entry": op["entry"]}}
    elif name in ("amend", "drop"):
        old = mine["entries"].get(op["target"])
        if old is None:
            return mine, "unknown_target"
        if name == "amend":
            row = {**old, "day": op.get("targetDay") or old["day"], "at": at, "entry": op["entry"]} if later(old) else old
        elif op.get("back"):
            row = {key: value for key, value in old.items() if key != "dropped"}
        else:
            row = {**old, "dropped": at}
        new["entries"] = {**mine["entries"], op["target"]: row}
    else:
        part = "prefs" if name == "pref" else "vars"
        if later(mine[part].get(op["name"])):
            new[part] = {**mine[part], op["name"]: {"value": op["value"], **cell}}
    return new, None


def names(kind, spec):
    """The items or $variables a version of the panel names."""
    if kind == "program":
        return VARIABLE.findall(spec["program"])
    return [item["id"] for item in spec.get("items", [])]


def check_update(mine, update):
    """Items the person has history in that the new version no longer names. Not empty: the update is refused."""
    kept = {*names(update["kind"], update["spec"]), *update.get("retire", ()), *(move["var"] for move in update.get("carry", ()))}
    held = [item for item, days in mine["counts"].items() if any(days.values())]
    held += [item for item, cell in mine["marks"].get("done", {}).items() if cell["value"]]
    held += [row["entry"]["item"] for row in mine["entries"].values() if "dropped" not in row and "item" in row["entry"]]
    held += [] if update["kind"] == "app" else mine["vars"]
    return [name for name in dict.fromkeys(held) if name not in kept and name not in mine["entries"]]


def plus(instant, **span):
    moved = datetime.fromisoformat(instant.replace("Z", "+00:00")) + timedelta(**span)
    return moved.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def migrate(old, run=None, state=None):
    """One record of the old panels.json as {spec, data, health, mine}. KeyError or TypeError when it is not such a record."""
    spec = {key: old[key] for key in ("id", "title", "icon", "createdAt", "updatedAt")}
    spec |= {"source": {"type": "none"}, "retired": [], "version": old.get("appBundle", {}).get("version", 1)}
    if old["kind"] == "data":
        spec |= {"kind": "facts", "spec": {}}
    elif old["kind"] == "app":
        spec |= {"kind": "app", "spec": {"html": old["appBundle"]["html"], "grants": old["grants"]}}
    elif old["kind"] == "genui":
        spec |= {"kind": "program", "spec": {"program": old["program"], "grants": old["grants"]}}
        if old.get("miniapp"):
            spec["spec"]["miniapp"] = True
    else:
        raise KeyError(f"unknown kind {old['kind']!r}")
    cells = state if isinstance(state, dict) else {} if state is None else {"": state}
    mine = empty_mine()
    mine["vars"] = {name: {"value": value, "at": old["createdAt"], "actor": "person"} for name, value in cells.items()}
    data = run["lastData"] if run else None
    if old["kind"] == "data":
        data = {"view": data if run else old.get("view")}
    health = {"kind": "ok", "freshAt": run["lastRunAt"], "staleAfter": plus(run["lastRunAt"], hours=SNAPSHOT_HOURS)} if run else {"kind": "still"}
    return {"spec": spec, "data": data, "health": health, "mine": mine}
