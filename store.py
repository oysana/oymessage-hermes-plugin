"""Profile-local panel specs and snapshots shared by REST and Hermes tools."""

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4


class PanelMissing(LookupError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class RevisionConflict(ValueError):
    pass


class Unchanged(Exception):
    """Raised inside ``JsonStore._write`` to leave the file exactly as it was."""


def atomic_write(path, write):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class JsonStore:
    def __init__(self, path, initial):
        self.file = path
        self.directory = path.parent
        self.initial = initial

    def stamp(self):
        """Changes whenever the file is replaced; None when there is no file."""
        try:
            info = self.file.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_mtime_ns, info.st_size

    def _read(self):
        try:
            with self.file.open(encoding="utf-8") as stream:
                return json.load(stream)
        except FileNotFoundError:
            return {"rev": 0, **self.initial()}

    @contextmanager
    def _write(self, expected_rev=None):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_fd = os.open(self.file.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self._read()
            if expected_rev is not None and state["rev"] != expected_rev:
                raise RevisionConflict("The stored revision changed. Read the latest record and retry.")
            state["rev"] += 1
            try:
                yield state
            except Unchanged:
                return
            atomic_write(self.file, lambda stream: json.dump(
                state, stream, ensure_ascii=True, allow_nan=False,
            ))


def is_mini_app(panel):
    """An HTML mini app, or an OpenUI one: a program with its own state, opened full screen from its Home tile."""
    return panel.get("kind") == "app" or (panel.get("kind") == "genui" and panel.get("miniapp") is True)


class PanelStore(JsonStore):
    def __init__(self, home, profile):
        super().__init__(home / "oymessage" / "panels.json", lambda: {"panels": {}, "runtimes": {}})
        self.profile = profile

    def list(self):
        state = self._read()
        return {
            "rev": state["rev"],
            "panels": list(state["panels"].values()),
            "runtimes": list(state["runtimes"].values()),
            "layout": state.get("layout", {}),
        }

    @staticmethod
    def _place(state, panel_id, pin=None, tile=None):
        """Where an item sits on Home is the person's: an agent's call sets it only when it says so, or for a new item.
        A new item is pinned unless the agent asked otherwise, and lands above every other item (Hark: new panels
        arrive at the top)."""
        layout = state.setdefault("layout", {})
        entry = layout.get(panel_id)
        if entry is None:
            orders = [item["order"] for item in layout.values() if "order" in item]
            entry = layout[panel_id] = {"pinned": pin is not False, "order": min(orders, default=1) - 1}
        elif pin is not None:
            entry["pinned"] = pin
        if tile is not None:
            entry["size"] = tile

    def get(self, panel_id):
        state = self._read()
        if panel_id not in state["panels"]:
            raise PanelMissing(panel_id)
        return state["panels"][panel_id], state["runtimes"].get(panel_id)

    def upsert(self, fields, *, pin=None, tile=None):
        with self._write() as state:
            # Only an ID replaces a panel. Two panels may share a title; an agent that wants a safe retry names its own ID.
            panel_id = fields.get("id") or str(uuid4())
            old = state["panels"].get(panel_id)
            if old and old.get("kind") != fields.get("kind"):
                raise RevisionConflict("Panel ID is already used for another kind")
            timestamp = now()
            panel = {
                **fields,
                "id": panel_id,
                "agent": self.profile,
                "rev": state["rev"],
                "createdAt": old["createdAt"] if old else timestamp,
                "updatedAt": timestamp,
            }
            if bundle := panel.get("appBundle"):
                previous = (old or {}).get("appBundle")
                if previous is not None:
                    changed = any(panel.get(key) != old.get(key) for key in ("title", "icon", "size", "grants"))
                    if changed or bundle["html"] != previous["html"]:
                        history = state.setdefault("appHistory", {}).setdefault(panel_id, [])
                        history.append(old)
                        panel["appBundle"] = {**bundle, "version": previous["version"] + 1}
                    else:
                        panel["appBundle"] = previous
            state["panels"][panel_id] = panel
            self._place(state, panel_id, pin, tile)
        return panel

    def put_layout(self, items):
        """The person's arrangement of Home: order, size and pin per item. Items deleted meanwhile are skipped."""
        with self._write() as state:
            layout = state.setdefault("layout", {})
            for item in items:
                if item["id"] not in state["panels"]:
                    continue
                entry = layout.setdefault(item["id"], {"pinned": True})
                entry.update({key: value for key, value in item.items() if key != "id"})
            return {"rev": state["rev"], "layout": layout}

    def delete(self, panel_id, *, kind=None):
        with self._write() as state:
            if panel_id not in state["panels"] or (kind and state["panels"][panel_id]["kind"] != kind):
                raise PanelMissing(panel_id)
            del state["panels"][panel_id]
            state.get("appHistory", {}).pop(panel_id, None)
            state.get("appState", {}).pop(panel_id, None)
            state.get("layout", {}).pop(panel_id, None)
            state["runtimes"].pop(panel_id, None)
            return {"id": panel_id, "rev": state["rev"]}

    def list_apps(self):
        state = self.list()
        return {"rev": state["rev"], "apps": [panel for panel in state["panels"] if panel["kind"] == "app"]}

    def _check_app(self, state, app_id, rev=None):
        panel = state["panels"].get(app_id)
        if not panel or not is_mini_app(panel):
            raise PanelMissing(app_id)
        if rev is not None and panel["rev"] != rev:
            raise RevisionConflict("Mini app has changed. Reload it and retry.")
        return panel

    def app_versions(self, app_id):
        state = self._read()
        current = self._check_app(state, app_id)
        return [*state.get("appHistory", {}).get(app_id, []), current]

    def get_app(self, app_id, version=None):
        versions = self.app_versions(app_id)
        if version is None:
            return versions[-1]
        for panel in versions:
            if panel.get("appBundle", {}).get("version") == version:
                return panel
        raise PanelMissing(app_id)

    def get_app_state(self, app_id, rev=None):
        state = self._read()
        self._check_app(state, app_id, rev)
        return {"state": state.get("appState", {}).get(app_id)}

    def put_app_state(self, app_id, body):
        with self._write() as state:
            self._check_app(state, app_id, body.rev)
            state.setdefault("appState", {})[app_id] = body.state
        return {"state": body.state}

    def put_data(self, panel_id, data):
        with self._write() as state:
            if panel_id not in state["panels"]:
                raise PanelMissing(panel_id)
            runtime = {"id": panel_id, "state": "ready", "lastData": data, "lastRunAt": now()}
            state["runtimes"][panel_id] = runtime
            return runtime
