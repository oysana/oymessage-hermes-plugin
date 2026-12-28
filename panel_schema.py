"""What an agent or a browser may send about a Home panel. Everything behind this file trusts its input."""

import hashlib
import json
import re
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, StringConstraints, ValidationError, model_validator,
)

from .app_html import APP_HTML_LIMIT, validate_app_html, validate_grants
from .icons import IconName
from .openui import validate_panel_program
from .sources import SOURCES, SourceDenied

DATA_LIMIT = 256 * 1024
VALUE_LIMIT = 64 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# Names every JavaScript object already has. The app keys its records by these ids.
TAKEN = {"constructor", "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable", "toLocaleString", "toString", "valueOf",
         "__proto__", "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__"}


class Sent(BaseModel):
    """Lenient about "8" for 8, strict about names: an unknown field is a mistake the sender should hear about."""

    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)


def one_line(value):
    """Panel text is one line. An agent that escaped its newlines twice wrote a literal backslash-n; neither shows."""
    if not isinstance(value, str):
        return value
    return " ".join(value.replace("\\n", " ").split())


def Text(limit):
    return Annotated[str, BeforeValidator(one_line), StringConstraints(min_length=1, max_length=limit)]


def _id(value):
    if not isinstance(value, str) or not ID.fullmatch(value) or value in TAKEN:
        raise ValueError("an id is Latin letters, digits, - and _, for example water or weather-astana")
    return value


EntityId = Annotated[str, BeforeValidator(_id)]
PanelId = EntityId


def _day(value):
    return date.fromisoformat(value).isoformat()


def _instant(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("a time needs its zone, for example 2026-12-25T09:00:00.000Z")
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


Day = Annotated[str, AfterValidator(_day), Field(description="2026-12-25")]
Instant = Annotated[str, AfterValidator(_instant)]
Url = Annotated[str, StringConstraints(max_length=2048, pattern=r"^https://[^\s@]+$")]
Number = Annotated[float, Field(allow_inf_nan=False)]


def whole(value):
    return int(value) if isinstance(value, float) and value.is_integer() else value


Amount = Annotated[Number, AfterValidator(whole)]


# ---- what a panel is, by kind ----

class Item(Sent):
    id: EntityId
    title: Text(120)
    detail: Text(200) | None = None


class Habit(Item):
    goal: Annotated[Amount, Field(gt=0)] | None = None
    unit: Text(16) | None = None
    weekdays: list[Annotated[int, Field(ge=1, le=7)]] | None = Field(default=None, min_length=1, max_length=7)


class Row(Item):
    group: Text(60) | None = None


class Step(Item):
    day: Day | None = None
    time: Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")] | None = None


class Measure(Item):
    unit: Text(16)
    goal: Amount | None = None
    better: Literal["up", "down"] | None = None


class Category(Item):
    limitMinor: Annotated[int, Field(ge=0)] | None = None


class Rows(Sent):
    @model_validator(mode="after")
    def check_ids(self):
        ids = [item.id for item in self.items]
        if twice := next((name for name in ids if ids.count(name) > 1), None):
            raise ValueError(f"two items share the id {twice!r}")
        return self


class HabitSpec(Rows):
    items: list[Habit] = Field(min_length=1, max_length=24)


class ChecklistSpec(Rows):
    items: list[Row] = Field(max_length=200)


class PlanSpec(Rows):
    items: list[Step] = Field(max_length=200)


class TrackerSpec(Rows):
    items: list[Measure] = Field(min_length=1, max_length=12)


class CountdownSpec(Sent):
    date: Day
    what: Text(120)


class BudgetSpec(Rows):
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
    period: Literal["week", "month"]
    items: list[Category] = Field(min_length=1, max_length=24)


class Place(Sent):
    name: Text(80)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class WeatherSpec(Sent):
    place: Place


class BriefSpec(Sent):
    topics: list[Text(120)] = Field(min_length=1, max_length=12)


class ProjectSpec(Sent):
    goal: Text(200) | None = None


class FactsSpec(Sent):
    pass


class ProgramSpec(Sent):
    program: str = Field(min_length=1, max_length=32_768)
    miniapp: bool | None = None
    grants: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check(self):
        validate_panel_program(self.program, set(validate_grants(self.grants)))
        return self


class AppSpec(Sent):
    html: str = Field(min_length=1, max_length=APP_HTML_LIMIT)
    grants: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check(self):
        validate_app_html(self.html)
        validate_grants(self.grants)
        return self


# ---- fresh data, by kind ----

class Note(Sent):
    note: Text(160) | None = None


class BriefItem(Item):
    title: Text(160)
    detail: Text(400) | None = None
    url: Url | None = None
    source: Text(60) | None = Field(default=None, alias="from")
    at: Instant | None = None


def _row_ids(value):
    """What the person has read is remembered by a row's id. Without one, the link or the title names the row."""
    if isinstance(value, dict) and isinstance(value.get("items"), list):
        value = {**value, "items": [
            {"id": hashlib.sha256(str(row.get("url") or row.get("title")).encode()).hexdigest()[:16], **row}
            if isinstance(row, dict) else row for row in value["items"]
        ]}
    return value


class BriefData(Note, Rows):
    items: list[BriefItem] = Field(max_length=20)
    _ids = model_validator(mode="before")(_row_ids)


class Milestone(Item):
    state: Literal["todo", "doing", "done"]
    due: Day | None = None


class ProjectData(Note, Rows):
    status: Literal["on_track", "at_risk", "blocked", "done"]
    summary: Text(280)
    items: list[Milestone] = Field(default_factory=list, max_length=40)
    _ids = model_validator(mode="before")(_row_ids)


class ViewSentence(Sent):
    lead: Text(140) = Field(description="The one fact that matters, with its unit: «48 200 ₸ за неделю».")
    tail: Text(200) | None = Field(default=None, description="Quiet context after the lead: «на 12 % больше прошлой».")


class ViewTile(Sent):
    label: Text(40)
    value: Text(24)
    unit: Text(12) | None = None


class ViewChart(Sent):
    labels: list[Text(12)] = Field(min_length=2, max_length=14)
    values: list[Amount] = Field(min_length=2, max_length=14)
    highlight: int | None = Field(default=None, ge=0, description="Index of the bar drawn in full ink, usually today.")

    @model_validator(mode="after")
    def check_lengths(self):
        if len(self.values) != len(self.labels):
            raise ValueError(f"chart.values has {len(self.values)} numbers; chart.labels has {len(self.labels)}")
        if any(value < 0 for value in self.values):
            raise ValueError("chart.values must not be negative")
        if self.highlight is not None and self.highlight >= len(self.values):
            raise ValueError(f"chart.highlight {self.highlight} is past the last bar ({len(self.values) - 1})")
        return self


class ViewRow(Sent):
    title: Text(80)
    meta: Text(40) | None = Field(default=None, description="A time or a source shown before the title.")
    value: Text(32) | None = None


class ViewAction(Sent):
    label: Text(24)
    prompt: Text(1000) | None = Field(default=None, description="Sent to this panel's agent as a visible message.")
    url: Url | None = None

    @model_validator(mode="after")
    def check_target(self):
        if (self.prompt is None) == (self.url is None):
            raise ValueError("an action takes exactly one of prompt or url")
        return self


class PanelView(Sent):
    """What a facts panel shows. OyMessage draws it; the agent never writes layout."""

    qualifier: Text(40) | None = Field(default=None, description="Shown after the title: «Продажи • ноябрь».")
    sentence: ViewSentence | None = None
    tiles: list[ViewTile] = Field(default_factory=list, max_length=4)
    chart: ViewChart | None = None
    rows: list[ViewRow] = Field(default_factory=list, max_length=8)
    note: Text(160) | None = None
    actions: list[ViewAction] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def check_content(self):
        if not (self.sentence or self.tiles or self.chart or self.rows):
            raise ValueError("a panel view needs a sentence, tiles, a chart or rows")
        return self


class FactsData(Note):
    view: PanelView

    @model_validator(mode="before")
    @classmethod
    def bare_view(cls, value):
        """Jobs made before the kinds existed send the view itself."""
        return {"view": value} if isinstance(value, dict) and "view" not in value and value.keys() - {"note"} else value


class WeatherData(Note):
    """Read by the plugin, never sent."""


KINDS = {
    "habit": (HabitSpec, Note, "{items: [{id, title, goal? per day, unit?, weekdays? 1-7, detail?}]}"),
    "checklist": (ChecklistSpec, Note, "{items: [{id, title, group?, detail?}]}"),
    "plan": (PlanSpec, Note, "{items: [{id, title, day? 2026-12-25, time? 09:30, detail?}]}"),
    "tracker": (TrackerSpec, Note, "{items: [{id, title, unit, goal?, better? up|down}]}"),
    "countdown": (CountdownSpec, Note, "{date: 2026-12-25, what}"),
    "budget": (BudgetSpec, Note, "{currency: KZT, period: week|month, items: [{id, title, limitMinor? 6000000 is 60 000 ₸}]}"),
    "weather": (WeatherSpec, WeatherData, "{place: {name, latitude, longitude}}"),
    "brief": (BriefSpec, BriefData, "{topics: [text]}"),
    "project": (ProjectSpec, ProjectData, "{goal?}"),
    "facts": (FactsSpec, FactsData, "{}"),
    "program": (ProgramSpec, None, "{program, grants?, miniapp?}"),
    "app": (AppSpec, None, "{html, grants?}"),
}
USES = {
    "habit": "something done every day: water, prayers, reading, steps",
    "checklist": "things to tick off once: shopping, packing, documents",
    "plan": "steps to follow: training, study, a trip",
    "tracker": "a number written down over months: weight, mileage, pages",
    "countdown": "days left until a date",
    "budget": "spending against limits",
    "weather": "the weather in a place; OyMessage reads it itself",
    "brief": "news or mail gathered regularly",
    "project": "the state of a piece of work and its milestones",
    "facts": "figures you already have or work out",
    "program": "a calculator or live data, only when nothing above fits",
    "app": "a game or a drawing in HTML, only when nothing above fits",
}
DATA_SHAPES = {
    "brief": '{"items": [{"title", "detail"?, "url"?, "from"?}], "note"?}',
    "project": '{"status": "on_track|at_risk|blocked|done", "summary", "items": [{"id", "title", "state": "todo|doing|done", "due"?}]}',
    "facts": '{"view": {"sentence"?: {"lead", "tail"?}, "tiles"?: [{"label", "value", "unit"?}], "chart"?: {"labels", "values", "highlight"?}, '
             '"rows"?: [{"title", "meta"?, "value"?}], "note"?}}',
    "program": "the JSON your program reads with Query(\"oy.panel_data\")",
    "app": "the JSON your app reads with oy.query('oy.panel_data')",
}
Kind = Literal[tuple(KINDS)]


def reason(exc, prefix="", shape=""):
    """The first problems of a refused call, each with the place to fix."""
    lines = []
    for error in exc.errors(include_input=False, include_context=False, include_url=False)[:4]:
        where = ".".join(str(part) for part in (prefix, *error["loc"]) if part != "")
        text = {"extra_forbidden": "no such field", "missing": "required"}.get(error["type"], error["msg"].removeprefix("Value error, "))
        lines.append(f"{where}: {text}" if where else text)
    return "; ".join(lines) + (f". Shape: {shape}" if shape else "")


def stored(model):
    return model.model_dump(mode="json", exclude_none=True, exclude_unset=True, by_alias=True)


def check_spec(kind, value):
    schema, _, shape = KINDS[kind]
    try:
        spec = stored(schema.model_validate(value))
    except ValidationError as exc:
        raise ValueError(reason(exc, "spec", "" if kind in ("program", "app") else f"{kind} takes spec {shape}")) from exc
    return {**spec, "grants": spec.get("grants", [])} if kind in ("program", "app") else spec


def check_data(kind, value):
    if len(json.dumps(value, ensure_ascii=True, allow_nan=False)) > DATA_LIMIT:
        raise ValueError("data exceeds 256 KiB")
    if kind == "weather":
        raise ValueError("OyMessage reads the weather itself; send no data")
    schema = KINDS[kind][1]
    if schema is None:
        return value
    try:
        return stored(schema.model_validate(value))
    except ValidationError as exc:
        raise ValueError(reason(exc, "data", f"{kind} takes data {DATA_SHAPES.get(kind, '{note?}')}")) from exc


# ---- who brings fresh data ----

class NoSource(Sent):
    type: Literal["none"]


class LiveSource(Sent):
    type: Literal["live"]
    name: Literal[tuple(SOURCES)]
    args: dict[str, JsonValue] = Field(default_factory=dict)
    everySec: int = Field(default=1800, ge=300, le=86_400)

    @model_validator(mode="after")
    def check_args(self):
        SOURCES[self.name][0].model_validate(self.args)
        return self


class AgentSource(Sent):
    type: Literal["agent"]
    cron: str
    prompt: Text(4000)

    @model_validator(mode="after")
    def check_cron(self):
        fields = self.cron.split()
        if len(fields) != 5 or not fields[0].isdigit() or int(fields[0]) > 59:
            raise ValueError('cron is five fields and runs hourly at most, for example "0 8 * * *" for 8:00 each day')
        self.cron = " ".join(fields)
        return self


Source = Annotated[NoSource | LiveSource | AgentSource, Field(discriminator="type")]
Tile = Literal["small", "wide", "tall"]


class CarryItem(Sent):
    var: str
    item: EntityId
    day: Day


class CarryName(Sent):
    var: str
    name: str = Field(alias="as", pattern=r"^\$[A-Za-z_]\w*$")


# A session or a job that started before the kinds existed still speaks the old names.
OLD_KINDS = {"genui": "program", "data": "facts"}
OLD_FIELDS = {"size", "refresh"}


class PanelUpsert(Sent):
    id: PanelId = Field(description="Names the subject for the panel's whole life: water, news-morning. The same id changes the panel and keeps its history.")
    kind: Kind = Field(description="The first that fits. " + " ".join(f"{kind}: {use}." for kind, use in USES.items()))
    title: Text(160)
    icon: IconName = "sparkles"
    source: Source | None = Field(default=None, description=(
        "Who brings fresh data. Leave it out when the person fills the panel, and for weather. agent: OyMessage makes the scheduled job itself, "
        'cron "0 8 * * *", prompt says what to bring. live: a read-only source for a program or an app.'))
    spec: dict[str, JsonValue] = Field(default_factory=dict, description="By kind. " + " ".join(f"{kind}: {shape}." for kind, (_, _, shape) in KINDS.items()))
    data: JsonValue = Field(default=None, description="Initial data for brief, project, facts, program or app, as in oy_panel_data_put.")
    retire: list[str] = Field(default_factory=list, description="Items or $variables you take away although the person has history in them.")
    carry: list[CarryItem | CarryName] = Field(default_factory=list, description=(
        'Moves an old $variable: {"var": "$water", "item": "water", "day": "2026-12-25"} into a count, {"var": "$a", "as": "$b"} to a new name.'))
    pin: bool | None = Field(default=None, description="New panels only: false keeps it off Home. The person arranges Home afterwards.")
    tile: Tile | None = Field(default=None, description="New panels only: small, wide or tall. Leave it out to let Home choose.")

    @model_validator(mode="before")
    @classmethod
    def gather(cls, value):
        """A session or a scheduled job from before the kinds writes a kind's own fields beside `kind`, under the old names."""
        if not isinstance(value, dict):
            return value
        kind = OLD_KINDS.get(value.get("kind"), value.get("kind"))
        if kind not in KINDS:
            return value
        sent = {key: item for key, item in value.items() if key not in OLD_FIELDS and item is not None}
        if kind not in ("program", "app"):
            sent.pop("grants", None)
        if kind == "facts" and "view" in sent:
            sent["data"] = {"view": sent.pop("view")}
        if kind == "app" and "app_html" in sent:
            sent["html"] = sent.pop("app_html")
        fields = KINDS[kind][0].model_fields
        outside = {key: sent.pop(key) for key in [key for key in sent if key in fields]}
        if outside and isinstance(sent.get("spec", {}), dict):
            sent["spec"] = {**outside, **sent.get("spec", {})}
        if sent.get("source") == "none":
            sent["source"] = {"type": "none"}
        return {**sent, "kind": kind}

    @model_validator(mode="after")
    def check(self):
        self.spec = check_spec(self.kind, self.spec)
        if self.kind == "weather":
            every = self.source.everySec if isinstance(self.source, LiveSource) else 1800
            self.source = LiveSource(type="live", name="oy.weather", args=place_args(self.spec["place"]), everySec=every)
        self.source = self.source or NoSource(type="none")
        if isinstance(self.source, LiveSource) and self.kind not in ("weather", "facts", "program", "app"):
            raise ValueError(f"{self.kind} takes no live source; use none, or agent with cron and prompt")
        if isinstance(self.source, LiveSource) and self.kind == "facts" and self.source.name != "oy.http_json":
            raise ValueError("facts shows figures you wrote: use an agent source, or a program that reads "
                             f"Query({self.source.name!r}, ...) itself")
        if self.data is not None:
            self.data = check_data(self.kind, self.data)
        elif self.kind in ("brief", "project", "facts") and isinstance(self.source, NoSource):
            raise ValueError(f"{self.kind} has nothing to show: send data {DATA_SHAPES[self.kind]}, or an agent source with cron and prompt")
        return self

    def record(self):
        return {**self.model_dump(mode="json", include={"id", "kind", "title", "icon", "spec"}), "source": self.source.model_dump(mode="json")}


def place_args(place):
    return {"latitude": place["latitude"], "longitude": place["longitude"]}


# ---- operations on the person's part ----

class Measured(Sent):
    type: Literal["measure"]
    item: EntityId
    value: Amount
    note: Text(200) | None = None


class Spent(Sent):
    type: Literal["spend"]
    item: EntityId
    amountMinor: int = Field(ge=-10**12, le=10**12)
    note: Text(200) | None = None


class OwnRow(Sent):
    type: Literal["own"]
    title: Text(200)
    group: Text(60) | None = None
    day: Day | None = None


class Remark(Sent):
    type: Literal["note"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


Entry = Annotated[Measured | Spent | OwnRow | Remark, Field(discriminator="type")]
ENTRIES = {"tracker": "measure", "budget": "spend", "checklist": "own", "plan": "own", "project": "note"}


class Tap(Sent):
    id: EntityId
    at: Instant
    day: Day


class CountOp(Tap):
    op: Literal["count"]
    item: EntityId
    by: Annotated[Amount, Field(ge=-10**6, le=10**6)]


class MarkOp(Tap):
    op: Literal["mark"]
    mark: Literal["done", "seen", "saved"]
    item: EntityId
    on: bool


class EntryOp(Tap):
    op: Literal["entry"]
    entry: Entry


class AmendOp(Tap):
    op: Literal["amend"]
    target: EntityId
    entry: Entry
    targetDay: Day | None = None


class DropOp(Tap):
    op: Literal["drop"]
    target: EntityId
    back: bool | None = None


PREFS = {
    "title": Text(160), "date": Day, "place": Place, "goals": dict[EntityId, Amount], "hidden": list[EntityId], "sound": bool,
}


class PrefOp(Tap):
    op: Literal["pref"]
    name: Literal[tuple(PREFS)]
    value: JsonValue

    @model_validator(mode="after")
    def check_value(self):
        if self.value is not None:
            self.value = Holder[self.name].model_validate({"value": self.value}).model_dump(mode="json")["value"]
        return self


class VarOp(Tap):
    op: Literal["var"]
    name: str = Field(max_length=128)
    value: JsonValue

    @model_validator(mode="after")
    def check_value(self):
        if self.name in TAKEN:
            raise ValueError("this name is reserved")
        if len(json.dumps(self.value, ensure_ascii=False, allow_nan=False).encode()) > VALUE_LIMIT:
            raise ValueError("one value holds at most 64 KiB")
        return self


def _holder(name, kind):
    from pydantic import create_model

    return create_model(f"{name.title()}Pref", __base__=Sent, value=(kind, ...))


Holder = {name: _holder(name, kind) for name, kind in PREFS.items()}
OPS = {"count": CountOp, "mark": MarkOp, "entry": EntryOp, "amend": AmendOp, "drop": DropOp, "pref": PrefOp, "var": VarOp}


def check_op(kind, value):
    """One op as the reducer takes it. ValueError names the problem."""
    schema = OPS.get(value.get("op")) if isinstance(value, dict) else None
    if schema is None:
        raise ValueError(f"op is one of {', '.join(OPS)}")
    try:
        op = stored(schema.model_validate(value))
    except ValidationError as exc:
        raise ValueError(reason(exc)) from exc
    if "entry" in op and op["entry"]["type"] != ENTRIES.get(kind):
        raise ValueError(f"{kind} takes entries of type {ENTRIES[kind]}" if kind in ENTRIES else f"{kind} takes no entries")
    # null is a real value here: it empties a variable, or gives a setting back to the agent's own
    return {**op, "value": value["value"] if op["op"] == "var" else op.get("value")} if op["op"] in ("pref", "var") else op
