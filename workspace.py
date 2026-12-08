"""OyMessage project tree, versioned documents, and app settings."""

import json
from pathlib import PurePosixPath
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, JsonValue, StrictBool, StrictInt, StringConstraints, field_validator, model_validator

from .service import EntityId, current_profile
from .sources import Args
from .store import JsonStore, RevisionConflict, atomic_write, now

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Format = Literal["md", "html", "json"]


class RecordMissing(LookupError):
    pass


class SpaceUpsert(Args):
    id: EntityId | None = None
    title: Title
    agents: list[EntityId] = Field(default_factory=list, max_length=100)


class RoomUpsert(Args):
    id: EntityId | None = None
    title: Title
    files: list[Annotated[str, StringConstraints(min_length=1, max_length=1024)]] = Field(
        default_factory=list, max_length=256,
    )
    memoryScope: EntityId | None = None

    @field_validator("files")
    @classmethod
    def validate_files(cls, files):
        for file in files:
            path = PurePosixPath(file)
            if path.is_absolute() or ".." in path.parts or not path.parts or "\\" in file or "\x00" in file:
                raise ValueError("Room files must be relative paths within the project")
        return files


class SessionLink(Args):
    targetId: str = Field(min_length=1, max_length=256)
    profile: EntityId


class SubroomUpsert(Args):
    id: EntityId | None = None
    title: Title
    kind: Literal["session", "room"]
    targetId: str = Field(min_length=1, max_length=256)
    profile: EntityId | None = None
    previousSession: SessionLink | None = None


class SubroomMove(Args):
    spaceId: EntityId
    roomId: EntityId


ProfileName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
HHMM = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


class PreferencesValues(Args):
    theme: Literal["system", "light", "dark"] | None = None
    lang: Literal["ru", "en"] | None = None
    sky: Literal["live", "day", "night"] | None = None
    quietOn: StrictBool | None = None
    quietFrom: HHMM | None = None
    quietTo: HHMM | None = None
    people: StrictBool | None = None
    rooms: Literal["all", "mentions", "off"] | None = None
    tasksDone: StrictBool | None = None
    reminders: StrictBool | None = None
    agentsAsk: StrictBool | None = None
    mainProfile: ProfileName | None = None
    profileName: Title | None = None
    profileTint: Literal["blue", "teal", "grey", "lavender", "orange"] | None = None


class PreferencesV1(Args):
    version: Literal[1]
    values: PreferencesValues
    updatedAt: dict[str, Annotated[StrictInt, Field(ge=0, le=9_007_199_254_740_991)]]

    @model_validator(mode="after")
    def matching_fields(self):
        fields = self.values.model_fields_set
        if fields != self.updatedAt.keys() or any(getattr(self.values, field) is None for field in fields):
            raise ValueError("Every preference must have a value and an updatedAt timestamp")
        return self


class SettingsPut(Args):
    settings: dict[str, JsonValue]
    rev: int | None = Field(default=None, ge=0)

    @field_validator("settings")
    @classmethod
    def validate_size(cls, value):
        json_payload(value, 64 * 1024)
        if "preferencesV1" in value:
            PreferencesV1.model_validate(value["preferencesV1"])
        return value


class ArtifactCreate(Args):
    title: Title
    format: Format
    content: JsonValue

    @model_validator(mode="after")
    def validate_content(self):
        artifact_content(self.content, self.format)
        return self


class ArtifactUpdate(ArtifactCreate):
    id: EntityId
    expectedVersion: int | None = Field(default=None, ge=1)


def json_payload(value, byte_limit):
    raw = json.dumps(value, ensure_ascii=True, allow_nan=False)
    if len(raw) > byte_limit:
        raise ValueError(f"JSON exceeds {byte_limit} bytes")
    return raw


def artifact_content(value, format_):
    limit = 1024 * 1024
    if format_ == "json":
        return json_payload(value, limit)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Markdown and HTML artifacts require nonblank text")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise ValueError("Artifact content must be valid UTF-8") from exc
    if size > limit:
        raise ValueError("Artifact content exceeds 1 MiB")
    return value


class SpaceStore(JsonStore):
    def __init__(self, home):
        super().__init__(home / "oymessage" / "spaces.json", lambda: {"spaces": {}})

    @staticmethod
    def _collection(state, space_id, room_id):
        spaces = state["spaces"]
        if space_id is None:
            return spaces, "rooms"
        try:
            rooms = spaces[space_id]["rooms"]
            if room_id is None:
                return rooms, "subrooms"
            return rooms[room_id]["subrooms"], None
        except KeyError as exc:
            raise RecordMissing("Space or room not found") from exc

    @staticmethod
    def _tree(node):
        record = dict(node)
        for name in ("rooms", "subrooms"):
            if name in record:
                record[name] = [SpaceStore._tree(child) for child in record[name].values()]
        return record

    def list(self):
        state = self._read()
        return {"rev": state["rev"], "spaces": [self._tree(space) for space in state["spaces"].values()]}

    def get(self, id_, space_id=None, room_id=None):
        state = self._read()
        collection, _ = self._collection(state, space_id, room_id)
        if id_ not in collection:
            raise RecordMissing("Space, room or subroom not found")
        return self._tree(collection[id_])

    def upsert(self, args, space_id=None, room_id=None):
        id_ = args.id or str(uuid4())
        with self._write() as state:
            collection, children = self._collection(state, space_id, room_id)
            old = collection.get(id_, {})
            record = {**args.model_dump(), "id": id_, "rev": state["rev"]}
            if children:
                record[children] = old.get(children, {})
            collection[id_] = record
        return self._tree(record)

    def delete(self, id_, space_id=None, room_id=None):
        with self._write() as state:
            collection, _ = self._collection(state, space_id, room_id)
            if id_ not in collection:
                raise RecordMissing("Space, room or subroom not found")
            del collection[id_]
        return {"id": id_, "rev": state["rev"]}

    def move_subroom(self, id_, space_id, room_id, target):
        with self._write() as state:
            source, _ = self._collection(state, space_id, room_id)
            destination, _ = self._collection(state, target.spaceId, target.roomId)
            if id_ not in source:
                raise RecordMissing("Subroom not found")
            if destination is not source and id_ in destination:
                raise RevisionConflict("Destination already contains this subroom ID")
            subroom = source.pop(id_)
            subroom["rev"] = state["rev"]
            destination[id_] = subroom
        return subroom


class SettingStore(JsonStore):
    def __init__(self, home):
        super().__init__(home / "oymessage" / "settings.json", lambda: {"settings": {}})

    def get(self):
        return self._read()

    def put(self, args):
        with self._write(expected_rev=args.rev) as state:
            state["settings"] = args.settings
        return state


class ArtifactStore(JsonStore):
    def __init__(self, home, profile):
        super().__init__(home / "oymessage" / "artifacts" / "index.json", lambda: {"artifacts": {}})
        self.profile = profile

    def list(self):
        state = self._read()
        return {
            "rev": state["rev"],
            "artifacts": [record["versions"][-1] for record in state["artifacts"].values()],
        }

    @staticmethod
    def _record(state, id_):
        if id_ not in state["artifacts"]:
            raise RecordMissing("Artifact not found")
        return state["artifacts"][id_]

    def versions(self, id_):
        return self._record(self._read(), id_)["versions"]

    def _path(self, metadata):
        return self.directory / metadata["id"] / f"v{metadata['version']}.{metadata['format']}"

    def get(self, id_, version=None):
        versions = self.versions(id_)
        if version is not None and not 1 <= version <= len(versions):
            raise RecordMissing("Artifact version not found")
        metadata = versions[-1 if version is None else version - 1]
        text = self._path(metadata).read_text(encoding="utf-8")
        return {**metadata, "content": json.loads(text) if metadata["format"] == "json" else text}

    def save(self, args):
        updating = isinstance(args, ArtifactUpdate)
        id_ = args.id if updating else str(uuid4())
        content = artifact_content(args.content, args.format)
        with self._write() as state:
            if updating:
                versions = self._record(state, id_)["versions"]
                if args.expectedVersion is not None and args.expectedVersion != len(versions):
                    raise RevisionConflict("Artifact version changed. Read the latest version and retry.")
            else:
                versions = []
                state["artifacts"][id_] = {"versions": versions}

            timestamp = now()
            metadata = {
                "id": id_,
                "title": args.title,
                "format": args.format,
                "agent": self.profile,
                "version": len(versions) + 1,
                "createdAt": versions[0]["createdAt"] if versions else timestamp,
                "updatedAt": timestamp,
            }
            # Readers only consult the committed index. A crash before publishing it
            # can leave an unindexed file that a retry with this version replaces.
            atomic_write(self._path(metadata), lambda stream: stream.write(content))
            versions.append(metadata)
        return metadata


def save_artifact(args):
    return ArtifactStore(*current_profile()).save(args)
