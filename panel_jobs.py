"""The Hermes job that brings a panel its data. The panel owns it: they are made, paused and removed together.

The job is found by the first line of its prompt, never by a stored job id, so a crash between the two files leaves
nothing to repair and a second call makes no second job."""

import inspect
import json
import logging
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone

from .panel_schema import DATA_SHAPES

log = logging.getLogger(__name__)
OWNER = "oymessage"


class ScheduleRefused(ValueError):
    pass


def mark(panel_id):
    return f"[OyMessage panel {panel_id}]"


def prompt(panel):
    shape = DATA_SHAPES.get(panel["kind"], '{"note": "one line"}')
    return "\n".join((
        mark(panel["id"]),
        f"Bring fresh data for the Home panel «{panel['title']}» in OyMessage: {panel['source']['prompt']}",
        f"Then call oy_panel_data_put once with id {json.dumps(panel['id'])} and data in this shape: {shape}.",
        "Use real sources only and write in the language of the request above.",
        "If you cannot get the data, call oy_panel_data_put with the id and failed: one short reason for the person. The panel then keeps its last good data.",
        "Do not create or change panels. Finish with one short line.",
    ))


def utc(value):
    if not value:
        return None
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def hermes_cron():
    """(cron.jobs, the cronjob tool), or (None, None): one without the other cannot keep a panel's job."""
    try:
        from cron import jobs
        from tools.cronjob_tools import cronjob
    except ImportError:
        return None, None
    return jobs, cronjob


def scheduled_run():
    """True inside a run that a schedule started, where nobody is there to agree."""
    try:
        from cron.execution_identity import current_cron_execution
    except ImportError:
        return False
    return current_cron_execution() is not None


class HermesJobs:
    """The cron store of one profile. A Hermes without these calls keeps the panels and has no schedules."""

    def __init__(self, home):
        self.home = home

    @contextmanager
    def _store(self):
        """Yields cron.jobs, or None when this Hermes has no cron we know."""
        jobs, _ = hermes_cron()
        if jobs is None:
            yield None
            return
        scope = getattr(jobs, "use_cron_store", None)
        with scope(self.home) if scope else nullcontext():
            yield jobs

    def _act(self, action, **fields):
        _, cronjob = hermes_cron()
        answer = json.loads(cronjob(action, **fields))
        # `job_saved`: the record is stored and only an outside scheduler did not hear of it; Hermes tells it again later.
        if (answer.get("success") is False or "error" in answer) and not answer.get("job_saved"):
            raise ScheduleRefused(f"Hermes refused the schedule: {answer.get('error')}")

    def all(self):
        """{panel id: its job}, or None when this Hermes has no cron."""
        with self._store() as jobs:
            if jobs is None:
                return None
            found = {}
            for job in jobs.list_jobs(include_disabled=True):
                first = str(job.get("prompt") or "").split("\n", 1)[0]
                if first.startswith("[OyMessage panel ") and first.endswith("]"):
                    found.setdefault(first[len("[OyMessage panel "):-1], job)
            return found

    def available(self):
        with self._store() as jobs:
            return jobs is not None

    def keep(self, panel, resume=False):
        """Make the job match the panel."""
        source = panel["source"]
        if source["type"] != "agent":
            if scheduled_run() and panel["id"] in (self.all() or {}):
                self._refuse_from_a_run()
            self.remove(panel["id"])
            return
        jobs = self.all()
        if jobs is None:
            return
        job = jobs.get(panel["id"])
        wanted = {"name": panel["title"], "schedule": source["cron"], "prompt": prompt(panel)}
        with self._store():
            if job is None:
                self._refuse_from_a_run()
                _, cronjob = hermes_cron()
                owner = {"_owner_plugin": OWNER} if "_owner_plugin" in inspect.signature(cronjob).parameters else {}
                self._act("create", deliver="local", **wanted, **owner)
                return
            changed = {key: value for key, value in wanted.items() if value != (
                (job.get("schedule") or {}).get("expr") if key == "schedule" else job.get(key))}
            if changed:
                self._refuse_from_a_run()
                self._act("update", job_id=job["id"], **changed)
            if resume and paused(job):
                self._refuse_from_a_run()
                self._act("resume", job_id=job["id"])

    def _refuse_from_a_run(self):
        """Hermes keeps scheduled runs from scheduling more unless the person allowed it. A panel is no way around that."""
        try:
            from cron.plugin_api import agent_scheduling_allowed
        except ImportError:
            return
        if scheduled_run() and not agent_scheduling_allowed():
            raise ScheduleRefused("A scheduled run may not make, change or stop a schedule in this profile. Do it from a chat")

    def _on(self, panel_id, action, **fields):
        """The person's own act on a panel never fails because of its schedule."""
        try:
            job = (self.all() or {}).get(panel_id)
            if job is not None:
                with self._store():
                    self._act(action, job_id=job["id"], **fields)
        except Exception:
            log.warning("OyMessage could not %s the job of panel %s", action, panel_id, exc_info=True)

    def pause(self, panel_id):
        self._on(panel_id, "pause", reason="The panel is in the bin")

    def remove(self, panel_id):
        self._on(panel_id, "remove")

    def run_soon(self, panel):
        """The person asked for fresh data now. False when this Hermes cannot do it."""
        self.keep(panel, resume=True)
        job = (self.all() or {}).get(panel["id"])
        if job is None:
            return False
        with self._store() as jobs:
            jobs.trigger_job(job["id"])
        return True

    def following(self, cron):
        """When the schedule fires next after now, or None when Hermes cannot say."""
        with self._store() as jobs:
            if jobs is None:
                return None
            return utc(jobs.compute_next_run(jobs.parse_schedule(cron)))


def paused(job):
    return not job.get("enabled", True) or job.get("state") == "paused"


def health(panel, run, job):
    """What the plugin knows about the age of a panel's data. `late` is the reader's to see: now > staleAfter."""
    run = run or {}
    fresh = run.get("freshAt")
    known = {"freshAt": fresh} if fresh else {}
    source = panel["source"]["type"]
    if source == "agent":
        if job is None:
            return {"kind": "stopped", "reason": "job_missing", **known}
        if paused(job):
            return {"kind": "stopped", "reason": "job_paused", **known}
        last = job.get("latest_execution") or {}
        began = utc(last.get("started_at") or last.get("claimed_at"))
        brought = bool(fresh and began and fresh >= began)
        status = str(job.get("last_status") or "")
        if (status == "error" or status.startswith("blocked")) and not brought:
            return {"kind": "stopped", "reason": "job_failed", **known}
        if last.get("finished_at") and not brought and run.get("triedAt", "") < (began or ""):
            return {"kind": "failed", "triedAt": utc(last["finished_at"]), "reason": "no_data", **known}
    if run.get("triedAt") and run["triedAt"] >= (fresh or ""):  # both may fall in one millisecond, and fresh data starts a new run
        return {"kind": "failed", "triedAt": run["triedAt"], "reason": run["reason"], **known}
    if fresh and not (source == "none" and panel["kind"] in ("habit", "checklist", "plan", "tracker", "countdown", "budget")):
        return {"kind": "ok", "freshAt": fresh, "staleAfter": run["staleAfter"]}
    return {"kind": "still" if source == "none" else "waiting"}
