"""Shared boundary for agent tool calls and the authenticated dashboard router."""

import json
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, JsonValue, StringConstraints, ValidationError, field_validator, model_validator

from .icons import IconName
from .app_html import APP_HTML_LIMIT, validate_app_html, validate_grants
from .openui import validate_program
from .sources import Args, PANEL_DATA_SOURCE, SOURCE_IDS, SOURCES, SourceDenied
from .store import PanelStore, RevisionConflict

EntityId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]

PanelId = EntityId


def one_line(value):
    """Panel text is one line. An agent that escaped its newlines twice wrote a literal backslash-n; neither shows."""
    if not isinstance(value, str):
        return value
    return " ".join(value.replace("\\n", " ").split())


def Text(limit):
    return Annotated[str, BeforeValidator(one_line), StringConstraints(min_length=1, max_length=limit)]


class ViewSentence(Args):
    lead: Text(140) = Field(description="The one fact that matters, with its unit: «48 200 ₸ за неделю».")
    tail: Text(200) | None = Field(default=None, description="Quiet context after the lead: «на 12 % больше прошлой».")


class ViewTile(Args):
    label: Text(40)
    value: Text(24)
    unit: Text(12) | None = None


class ViewChart(Args):
    labels: list[Text(12)] = Field(min_length=2, max_length=14)
    values: list[float] = Field(min_length=2, max_length=14)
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


class ViewRow(Args):
    title: Text(80)
    meta: Text(40) | None = Field(default=None, description="A time or a source shown before the title.")
    value: Text(32) | None = None


class ViewAction(Args):
    label: Text(24)
    prompt: Text(1000) | None = Field(default=None, description="Sent to this panel's agent as a visible message.")
    url: str | None = Field(default=None, max_length=2048, pattern=r"^https://[^\s@]+$")

    @model_validator(mode="after")
    def check_target(self):
        if (self.prompt is None) == (self.url is None):
            raise ValueError("an action takes exactly one of prompt or url")
        return self


class PanelView(Args):
    """What a data panel shows. OyMessage draws it in one Home layout; the agent never writes layout code."""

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


def view_payload(value):
    """A validated view as stored: absent optional fields are left out."""
    view = value if isinstance(value, PanelView) else PanelView.model_validate(value)
    return view.model_dump(mode="json", exclude_none=True, exclude_defaults=True)


class Refresh(Args):
    everySec: int | None = Field(default=None, ge=1)
    cron: str | None = Field(default=None, min_length=1, max_length=128)
    onOpen: bool


Tile = Literal["small", "wide", "tall"]
PIN = "Keep it on Home. Default true for a new item; send false only when the person asked not to pin it."
TILE = "Tile on Home: small (one cell), wide (two cells across) or tall (two cells down). Leave it out to let Home choose."


class PanelUpsert(Args):
    id: PanelId | None = None
    title: Text(160)
    icon: IconName
    kind: Literal["genui", "app", "data"]
    program: str | None = Field(default=None, min_length=1, max_length=32_768)
    app_html: str | None = Field(default=None, min_length=1, max_length=APP_HTML_LIMIT)
    view: PanelView | None = None
    grants: list[str] = Field(max_length=len(SOURCE_IDS))
    size: Literal["S", "M", "L"]
    refresh: Refresh
    miniapp: bool | None = Field(default=None, description="genui only: an OpenUI mini app with $state, opened full screen from its tile.")
    pin: bool | None = Field(default=None, description=PIN)
    tile: Tile | None = Field(default=None, description=TILE)

    @model_validator(mode="after")
    def check_panel(self):
        if not self.title.strip():
            raise ValueError("title cannot be blank")
        if self.miniapp and self.kind != "genui":
            raise ValueError("miniapp applies to genui programs; an HTML mini app uses oy_app_upsert")
        grants = set(validate_grants(self.grants))
        if self.kind == "data":
            if self.view is None or self.program is not None or self.app_html is not None:
                raise ValueError("data panels require view and accept no program or app_html")
            # a data panel reads only its own snapshot; fresh data arrives through oy_panel_data_put
            self.grants = [PANEL_DATA_SOURCE]
        elif self.view is not None:
            raise ValueError("only data panels accept view")
        elif self.kind == "genui":
            if self.program is None or self.app_html is not None:
                raise ValueError("genui panels require program and accept no app_html")
            validate_program(self.program, grants)
        elif self.app_html is None or self.program is not None:
            raise ValueError("app panels require app_html and accept no program")
        else:
            validate_app_html(self.app_html)
        return self


class AppUpsert(Args):
    id: PanelId | None = None
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    icon: IconName
    html: str = Field(min_length=1, max_length=APP_HTML_LIMIT)
    grants: list[str] = Field(max_length=len(SOURCE_IDS))
    size: Literal["S", "M", "L"]
    pin: bool | None = Field(default=None, description=PIN)
    tile: Tile | None = Field(default=None, description=TILE)

    _check_html = field_validator("html")(validate_app_html)
    _check_grants = field_validator("grants")(validate_grants)


class MiniAppUpsert(Args):
    """An OpenUI mini app: a Card program whose $variables are its state, changed by @Set and @Reset buttons."""

    id: PanelId | None = Field(default=None, description="A short id that names the app (tip-calc); a retry with it replaces the app.")
    title: Text(160)
    icon: IconName
    program: str = Field(min_length=1, max_length=32_768, description="OpenUI Lang. root = Card([...]) first; $variables hold the state.")
    grants: list[str] = Field(default_factory=list, max_length=len(SOURCE_IDS))
    pin: bool | None = Field(default=None, description=PIN)
    tile: Tile | None = Field(default=None, description=TILE)

    @model_validator(mode="after")
    def check_program(self):
        validate_program(self.program, set(validate_grants(self.grants)))
        return self


class LayoutItem(Args):
    id: PanelId
    order: float | None = Field(default=None, allow_inf_nan=False)
    size: Tile | None = None
    pinned: bool | None = None


class LayoutPut(Args):
    items: list[LayoutItem] = Field(max_length=500)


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


class PanelDelete(Args):
    id: PanelId


class AppStateToolPut(AppStatePut):
    id: PanelId


class PanelDataPut(PanelDelete):
    data: JsonValue

    @model_validator(mode="after")
    def check_size(self):
        if len(json.dumps(self.data, ensure_ascii=True, allow_nan=False)) > 256 * 1024:
            raise ValueError("panel data exceeds 256 KiB")
        return self


class Query(Args):
    source: str = Field(max_length=128)
    args: dict[str, JsonValue]
    panelId: PanelId | None = None
    appRev: int | None = Field(default=None, ge=1)


def current_profile():
    from hermes_cli.profiles import current_profile_name
    from hermes_constants import get_hermes_home

    return get_hermes_home(), current_profile_name("default")


def current_store():
    return PanelStore(*current_profile())


def placement(fields):
    return {"pin": fields.pop("pin", None), "tile": fields.pop("tile", None)}


def upsert(args):
    fields = args.model_dump(exclude_none=True)
    place = placement(fields)
    if fields.get("miniapp") is not True:
        fields.pop("miniapp", None)
    if args.view is not None:
        fields["view"] = view_payload(args.view)
    if args.app_html is not None:
        fields["appBundle"] = {"html": fields.pop("app_html"), "version": 1}
    return current_store().upsert(fields, **place)


def upsert_app(args):
    fields = args.model_dump(exclude_none=True)
    place = placement(fields)
    fields["appBundle"] = {"html": fields.pop("html"), "version": 1}
    return current_store().upsert({**fields, "kind": "app", "refresh": {"onOpen": True}}, **place)


def upsert_miniapp(args):
    fields = args.model_dump(exclude_none=True)
    place = placement(fields)
    return current_store().upsert({
        **fields, "kind": "genui", "miniapp": True, "size": "M", "refresh": {"onOpen": False},
    }, **place)


def put_layout(args):
    return current_store().put_layout([item.model_dump(exclude_none=True) for item in args.items])


def delete_app(args):
    return current_store().delete(args.id, kind="app")


def get_app_state(args):
    store = current_store()
    app = store.get_app(args.id)
    return {"id": args.id, "rev": app["rev"], **store.get_app_state(args.id)}


def put_app_state(args):
    return {"id": args.id, **current_store().put_app_state(args.id, args)}


def delete(args):
    return current_store().delete(args.id)


def put_data(args):
    store = current_store()
    panel, _runtime = store.get(args.id)
    data = args.data
    if panel.get("kind") == "data":
        try:
            data = view_payload(data)
        except ValidationError as exc:
            error = exc.errors(include_input=False, include_context=False)[0]
            where = ".".join(str(part) for part in error["loc"])
            raise ValueError(f"{where}: {error['msg']}" if where else error["msg"]) from exc
    return store.put_data(args.id, data)


def query(request):
    if request.source not in SOURCE_IDS:
        raise SourceDenied("Source is outside the OyMessage allowlist")

    runtime = None
    if request.panelId is not None:
        panel, runtime = current_store().get(request.panelId)
        if request.appRev is not None and (panel["kind"] != "app" or panel["rev"] != request.appRev):
            raise RevisionConflict("Mini app has changed. Reload it and retry.")
        if request.source not in panel["grants"]:
            raise SourceDenied("Source is outside the panel's grants")

    if request.source == PANEL_DATA_SOURCE:
        Args.model_validate(request.args)
        if request.panelId is None:
            raise SourceDenied("oy.panel_data requires a panelId")
        return runtime["lastData"] if runtime else None

    schema, handler, _ = SOURCES[request.source]
    return handler(schema.model_validate(request.args))
