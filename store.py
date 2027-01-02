"""Profile-local records shared by REST and Hermes tools.

A panel is three records with three writers. No call writes another writer's record:
the agent's spec and the last fresh data in panels.json, and the person's part in mine/<id>.json."""

import json
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from . import panel_model
from .panel_jobs import scheduled_run
from .panel_model import plus
from .panel_schema import ID, check_op

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def wait_for(lock):
    """Holds the lock file until it is closed, on every system Hermes runs on."""
    if fcntl:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return
    while True:
        try:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:  # another process holds it
            time.sleep(0.01)


def replace(temporary, path):
    """Windows refuses to replace a file while somebody reads it, and a read here takes a moment."""
    for left in range(100, -1, -1):
        try:
            return os.replace(temporary, path)
        except PermissionError:
            if fcntl or not left:
                raise
            time.sleep(0.01)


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
        replace(temporary, path)
        if not hasattr(os, "O_DIRECTORY"):
            return  # Windows keeps no separate record of a directory to flush
        directory_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class JsonStore:
    def __init__(self, path, initial, lock=None):
        self.file = path
        self.directory = path.parent
        self.lock = lock or path.with_suffix(".lock")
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
    def _locked(self):
        self.lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_fd = os.open(self.lock, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "r+") as lock:
            wait_for(lock)
            yield

    def _save(self, state):
        atomic_write(self.file, lambda stream: json.dump(state, stream, ensure_ascii=True, allow_nan=False))

    @contextmanager
    def _write(self, expected_rev=None):
        with self._locked():
            state = self._read()
            if expected_rev is not None and state["rev"] != expected_rev:
                raise RevisionConflict("The stored revision changed. Read the latest record and retry.")
            state["rev"] += 1
            try:
                yield state
            except Unchanged:
                return
            self._save(state)


BIN_DAYS = 30
VERSIONS = 20
LAYOUT = 2  # the shape of panels.json; the file without a number is the one from before the kinds


class HistoryHeld(ValueError):
    """The agent's new version would take away something the person has history in."""


class Mine(JsonStore):
    """The person's part of one panel."""

    def __init__(self, folder, panel_id):
        # One lock for all of them: a tap is short, and a removed panel leaves no lock file behind.
        super().__init__(folder / "mine" / f"{panel_id}.json", panel_model.empty_mine, folder / "mine.lock")

    def read(self):
        return self._read()

    def apply(self, ops, actor, kind_of):
        """Ops arrive as sent. One that makes no sense is refused by name, so the rest of a queue still goes through."""
        with self._locked():
            kind = kind_of()
            before = mine = self._read()
            refused = []
            for sent in ops:
                try:
                    op = check_op(kind, sent)
                except ValueError as exc:
                    refused.append({"id": sent.get("id") if isinstance(sent, dict) else None, "why": "invalid", "detail": str(exc)})
                    continue
                mine, why = panel_model.apply(mine, kind, op, actor, now())
                if why:
                    refused.append({"id": op["id"], "why": why})
            if mine is not before:
                self._save(mine)
            return mine, refused

    def erase(self):
        with self._locked():
            self.file.unlink(missing_ok=True)


class PanelStore(JsonStore):
    def __init__(self, home, profile, jobs=None):
        folder = home / "oymessage"
        super().__init__(folder / "panels.json", lambda: {"v": LAYOUT, "panels": {}, "runs": {}, "layout": {}, "bin": {}, "broken": {}})
        self.profile = profile
        self.jobs = jobs

    def mine(self, panel_id):
        return Mine(self.directory, panel_id)

    def history(self, panel_id):
        return JsonStore(self.directory / "history" / f"{panel_id}.json", lambda: {"versions": []})

    # ---- the one move from the old file ----

    def read(self):
        state = self._read()
        if state.get("v") != LAYOUT:
            self._move()
            state = self._read()
        return state

    @contextmanager
    def _write(self, expected_rev=None):
        if self._read().get("v") != LAYOUT:
            self._move()
        with super()._write(expected_rev) as state:
            yield state

    def _move(self):
        """Every step can be repeated: the last one, replacing panels.json, is what makes the move happen."""
        with super()._write() as state:
            if state.get("v") == LAYOUT:
                raise Unchanged
            self._keep_original()
            old = {**state, "panels": dict(state.get("panels", {}))}
            state.clear()
            state.update({**self.initial(), "rev": old["rev"], "layout": old.get("layout", {})})
            for panel_id, panel in old["panels"].items():
                run, saved = old.get("runtimes", {}).get(panel_id), old.get("appState", {}).get(panel_id)
                try:
                    if not ID.fullmatch(panel_id) or panel["id"] != panel_id:
                        raise KeyError("id")
                    moved = panel_model.migrate(panel, run, saved)
                    versions = [panel_model.migrate(earlier)["spec"] for earlier in old.get("appHistory", {}).get(panel_id, [])]
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    state["broken"][panel_id] = {"panel": panel, "runtime": run, "state": saved, "reason": repr(exc)}
                    continue
                self._carry_state(panel_id, moved["mine"])
                if versions:
                    with self.history(panel_id)._write() as kept:
                        if kept["versions"]:
                            raise Unchanged
                        kept["versions"] = versions
                state["panels"][panel_id] = {**moved["spec"], "rev": state["rev"]}
                if run:
                    state["runs"][panel_id] = {"data": moved["data"], "freshAt": moved["health"]["freshAt"], "staleAfter": moved["health"]["staleAfter"]}
                elif moved["data"] is not None:
                    state["runs"][panel_id] = {"data": moved["data"]}
                if panel.get("size") == "L":
                    state["layout"].setdefault(panel_id, {"pinned": True}).setdefault("size", "wide")

    def _keep_original(self):
        original = self.file.read_bytes()
        number = 1
        while (copy := self.directory / ("panels.v1.json" if number == 1 else f"panels.v1-{number}.json")).exists():
            if copy.read_bytes() == original:
                return
            number += 1
        atomic_write(copy, lambda stream: stream.write(original.decode("utf-8")))

    def _carry_state(self, panel_id, moved):
        """A crash may have left this file already, and a tap may have changed it since."""
        store = self.mine(panel_id)
        with store._locked():
            mine = store._read()
            if missing := {name: cell for name, cell in moved["vars"].items() if name not in mine["vars"]}:
                store._save({**mine, "rev": mine["rev"] + 1, "vars": {**mine["vars"], **missing}})

    # ---- the agent's record ----

    def get(self, panel_id):
        state = self.read()
        if panel_id not in state["panels"]:
            raise PanelMissing(panel_id)
        return state["panels"][panel_id], state["runs"].get(panel_id)

    @staticmethod
    def _place(state, panel_id, pin=None, tile=None):
        """Where an item sits on Home is the person's: an agent has a say only for a new item. It is pinned unless the
        agent asked otherwise, and lands above every other item (Hark: new panels arrive at the top)."""
        layout = state["layout"]
        if panel_id not in layout:
            orders = [item["order"] for item in layout.values() if "order" in item]
            layout[panel_id] = {"pinned": pin is not False, "order": min(orders, default=1) - 1, **({"size": tile} if tile else {})}

    def title(self, panel):
        """The person's own name for a panel wins over the agent's."""
        return ((self.mine(panel["id"]).read()["prefs"].get("title") or {}).get("value")) or panel["title"]

    def refuse_twin(self, fields, state=None):
        state = state or self.read()

        def plain(title):
            return " ".join(title.casefold().split())

        for panel in state["panels"].values():
            if panel["id"].casefold() == fields["id"].casefold():
                raise RevisionConflict(f"The id {fields['id']!r} differs from {panel['id']!r} only by case. Use {panel['id']!r}, or choose another id")
            thrown = state["bin"].get(panel["id"])
            if panel["kind"] != fields["kind"] or (thrown and thrown["by"] == "person"):
                continue
            if plain(fields["title"]) in (plain(panel["title"]), plain(self.title(panel))):
                where = " in the bin" if thrown else ""
                raise RevisionConflict(f"There is already a {panel['kind']} panel {panel['title']!r}{where} with the id {panel['id']!r}. "
                                       "Use that id: it keeps the person's history. For a different subject choose another title")

    def upsert(self, fields, *, data=None, retire=(), carry=(), pin=None, tile=None):
        """(the stored panel, whether it came back from the bin)"""
        with self._write() as state:
            panel_id = fields["id"]
            old = state["panels"].get(panel_id)
            if old is None:
                self.refuse_twin(fields, state)
            retired = {*(old["retired"] if old else ()), *retire}
            self._check_history(panel_id, {**fields, "retire": retired, "carry": carry})
            if carry:
                self._carry(panel_id, carry)
            named = panel_model.names(fields["kind"], fields["spec"])
            content = {**fields, "retired": sorted(retired.union(move["var"] for move in carry).difference(named))}
            timestamp = now()
            thrown = state["bin"].get(panel_id)
            if thrown and thrown["by"] == "person" and scheduled_run():
                raise RevisionConflict(f"The person threw the panel {panel_id!r} away. Only a chat with them brings it back. Finish without it")
            back = state["bin"].pop(panel_id, None) is not None
            if self.jobs:
                self.jobs.keep(content, resume=back)
            if old is None or any(old[key] != value for key, value in content.items()):
                if old:
                    self._remember(old)
                state["panels"][panel_id] = {
                    **content, "version": old["version"] + 1 if old else 1, "rev": state["rev"],
                    "createdAt": old["createdAt"] if old else timestamp, "updatedAt": timestamp,
                }
            if old and old["kind"] != fields["kind"]:
                state["runs"].pop(panel_id, None)
            if data is not None:
                state["runs"][panel_id] = self._fresh(content, data, timestamp)
            self._place(state, panel_id, pin, tile)
            return state["panels"][panel_id], back

    def _check_history(self, panel_id, update):
        mine = self.mine(panel_id).read()
        lost = panel_model.check_update(mine, update)
        if not lost:
            return

        def held(name):
            if days := sum(1 for count in mine["counts"].get(name, {}).values() if count):
                return f"{name!r} holds {days} {'day' if days == 1 else 'days'} of the person's marks"
            if name in mine["vars"]:
                return f"{name!r} holds the person's value {json.dumps(mine['vars'][name]['value'], ensure_ascii=False)[:60]}"
            rows = sum(1 for row in mine["entries"].values() if row["entry"].get("item") == name and "dropped" not in row)
            return f"{name!r} holds {rows} {'entry' if rows == 1 else 'entries'} of the person" if rows else f"{name!r} is ticked by the person"

        way = ' or carry, for example carry: [{"var": "%s", "item": "water", "day": "%s"}]' % (lost[0], now()[:10]) if lost[0] in mine["vars"] else ""
        raise HistoryHeld(f"{'; '.join(map(held, lost[:5]))}. Keep the id, or pass retire: {json.dumps(lost, ensure_ascii=False)}{way}. "
                          "Retired history stays stored")

    def _carry(self, panel_id, carry):
        """An old $variable becomes a day's count or a new name. The op id is made of the move, so a repeat adds nothing."""
        store = self.mine(panel_id)
        mine = store.read()
        ops = []
        for move in carry:
            cell = mine["vars"].get(move["var"])
            if cell is None:
                raise ValueError(f"carry: the panel holds no {move['var']!r}")
            tap = {"id": "carry-" + "-".join(str(part).strip("$") for part in move.values()), "at": cell["at"]}
            if "as" in move:
                ops.append(("program", {**tap, "day": cell["at"][:10], "op": "var", "name": move["as"], "value": cell["value"]}, cell["actor"]))
            elif isinstance(cell["value"], (bool, int, float)) and cell["value"] >= 0:
                ops.append(("habit", {**tap, "day": move["day"], "op": "count", "item": move["item"], "by": int(cell["value"]) if isinstance(cell["value"], bool) else cell["value"]}, "person"))
            else:
                raise ValueError(f"carry: {move['var']!r} holds {json.dumps(cell['value'], ensure_ascii=False)[:60]}, and only a number from zero up becomes a count. Retire it and log what matters with oy_panel_log")
        with store._locked():
            mine = store._read()
            for kind, op, actor in ops:
                mine, _ = panel_model.apply(mine, kind, op, actor, now())
            store._save(mine)

    def _remember(self, panel):
        with self.history(panel["id"])._write() as kept:
            if kept["versions"] and kept["versions"][-1]["version"] >= panel["version"]:
                raise Unchanged  # a crash came between this file and panels.json
            kept["versions"] = [*kept["versions"], panel][-VERSIONS:]

    def versions(self, panel_id):
        return [*self.history(panel_id)._read()["versions"], self.get(panel_id)[0]]

    # ---- fresh data ----

    def _fresh(self, panel, data, at, of=None):
        source = panel["source"]
        if source["type"] == "live":
            until = plus(at, seconds=2 * source["everySec"])
        else:
            following = self.jobs.following(source["cron"]) if self.jobs and source["type"] == "agent" else None
            until = plus(following, hours=2) if following else plus(at, hours=panel_model.SNAPSHOT_HOURS)
        return {"data": data, "freshAt": at, "staleAfter": until, **({"of": of} if of else {})}

    def put_data(self, panel_id, check, of=None):
        with self._write() as state:
            panel = self._visible(state, panel_id)
            state["runs"][panel_id] = self._fresh(panel, check(panel), now(), of)
            return state["runs"][panel_id]

    def put_failure(self, panel_id, reason, of=None):
        """The last good data stays: a failure is noted beside it."""
        with self._write() as state:
            self._visible(state, panel_id)
            run = state["runs"].setdefault(panel_id, {})
            run.update(triedAt=now(), reason=reason, **({"triedOf": of} if of else {}))
            return run

    @staticmethod
    def _visible(state, panel_id):
        if panel_id not in state["panels"]:
            raise PanelMissing(panel_id)
        if panel_id in state["bin"]:
            raise RevisionConflict("This panel is in the person's bin")
        return state["panels"][panel_id]

    # ---- the person's record ----

    def put_ops(self, panel_id, ops, actor):
        """A panel in the bin still takes ops: a phone that was offline sends its taps before «Вернуть» does."""
        self.read()
        return self.mine(panel_id).apply(ops, actor, lambda: self.get(panel_id)[0]["kind"])

    def put_layout(self, items):
        """The person's arrangement of Home: order, size and pin per item. Items deleted meanwhile are skipped."""
        with self._write() as state:
            for item in items:
                if item["id"] in state["panels"]:
                    entry = state["layout"].setdefault(item["id"], {"pinned": True})
                    entry.update({key: value for key, value in item.items() if key != "id"})
            return {"rev": state["rev"], "layout": state["layout"]}

    # ---- the bin ----

    def throw(self, panel_id, by):
        with self._write() as state:
            if panel_id not in state["panels"]:
                raise PanelMissing(panel_id)
            if panel_id in state["bin"]:
                raise Unchanged
            state["bin"][panel_id] = {"at": now(), "by": by}
            if self.jobs:
                self.jobs.pause(panel_id)

    def restore(self, panel_id):
        with self._write() as state:
            if panel_id not in state["panels"]:
                raise PanelMissing(panel_id)
            if state["bin"].pop(panel_id, None) is None:
                raise Unchanged
            if self.jobs:
                self.jobs.keep(state["panels"][panel_id], resume=True)

    def erase(self, panel_id):
        def forget():
            self.mine(panel_id).erase()
            self.history(panel_id).file.unlink(missing_ok=True)

        with self._write() as state:
            if panel_id not in state["panels"]:
                raise PanelMissing(panel_id)
            forget()
            for part in ("panels", "runs", "layout", "bin"):
                state[part].pop(panel_id, None)
            if self.jobs:
                self.jobs.remove(panel_id)
        forget()  # a tap may have come between the first time and the save

    def sweep(self):
        limit = plus(now(), days=-BIN_DAYS)
        for panel_id, thrown in self.read()["bin"].items():
            if thrown["at"] < limit:
                self.erase(panel_id)
