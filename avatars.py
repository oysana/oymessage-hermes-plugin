"""Profile avatar identity at the OyMessage bridge boundary."""

import json

from .store import JsonStore, Unchanged

BOT_IDS = ("ghost", "cat", "cloud", "mug", "brain", "rocket", "star", "bunny")
ASSET_EXTS = ("png", "jpg", "webp")


def _yaml_scalar_to_json(value):
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else str(value)


def _json_copy(value):
    try:
        return json.loads(json.dumps(value, default=_yaml_scalar_to_json, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None


def read_profile_ui_meta(home):
    """Canonical profile.yaml UI metadata as JSON, with corrupt input treated as absent."""
    try:
        import hermes_yaml as yaml

        path = home / "profile.yaml"
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.is_file() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return None, {}
    ui_meta = data.get("ui_meta")
    clean_meta = _json_copy(ui_meta) if isinstance(ui_meta, dict) and ui_meta else None
    raw_revisions = data.get("_ui_meta_revisions")
    revisions = {
        str(key): max(0, int(value)) for key, value in raw_revisions.items()
        if isinstance(value, int) and not isinstance(value, bool)
    } if isinstance(raw_revisions, dict) else {}
    return clean_meta, revisions


def has_profile_avatar(home):
    assets = home / "assets"
    return any((assets / f"avatar.{ext}").is_file() for ext in ASSET_EXTS)


def canonical_shape(ui_meta):
    if not isinstance(ui_meta, dict):
        return False, None
    bots = ui_meta.get("hermes-bots")
    if not isinstance(bots, dict) or "shape" not in bots:
        return False, None
    return True, bots.get("shape")


def public_ui_meta(ui_meta):
    """The only profile metadata a paired browser needs: whether a canonical bot shape exists."""
    present, shape = canonical_shape(ui_meta)
    if not present:
        return None
    return {"hermes-bots": {"shape": shape if shape is None or isinstance(shape, (str, int, float, bool)) else None}}


def _hash_text(text):
    value = 0
    for char in text:
        value = (value * 31 + ord(char)) & 0xFFFFFFFF
    return value


def _preferred_bot_ids(name):
    start = _hash_text(name) % len(BOT_IDS)
    return BOT_IDS[start:] + BOT_IDS[:start]


def _bot(shape):
    return {"kind": "bot", "shape": shape}


def _overflow():
    return {"kind": "monogram", "reason": "overflow"}


def _valid_assignment(value):
    if not isinstance(value, dict):
        return None
    if value.get("kind") == "bot" and value.get("shape") in BOT_IDS:
        return _bot(value["shape"])
    if value.get("kind") == "monogram" and value.get("reason") == "overflow":
        return _overflow()
    return None


class AvatarStore(JsonStore):
    def __init__(self, home):
        super().__init__(home / "oymessage" / "avatars.json", lambda: {"assignments": {}})

    def assign(self, names, reserved=()):
        wanted = sorted(dict.fromkeys(names))
        reserved_shapes = {shape for shape in reserved if shape in BOT_IDS}
        result = {}
        with self._write() as state:
            stored = state.get("assignments")
            if not isinstance(stored, dict):
                stored = {}
            assignments = {}
            changed = not isinstance(state.get("assignments"), dict)
            for name in sorted(stored):
                assignment = _valid_assignment(stored[name])
                if assignment is None:
                    changed = True
                else:
                    assignments[name] = assignment

            used = set(reserved_shapes)
            for name, assignment in assignments.items():
                if name not in wanted and assignment["kind"] == "bot":
                    used.add(assignment["shape"])

            taken = set()
            missing = []
            for name in wanted:
                assignment = assignments.get(name)
                if assignment is None:
                    missing.append(name)
                elif assignment["kind"] == "monogram":
                    result[name] = dict(assignment)
                elif assignment["shape"] not in used and assignment["shape"] not in taken:
                    result[name] = dict(assignment)
                    taken.add(assignment["shape"])
                else:
                    missing.append(name)

            for name in missing:
                shape = next((
                    candidate for candidate in _preferred_bot_ids(name)
                    if candidate not in used and candidate not in taken
                ), None)
                assignment = _bot(shape) if shape else _overflow()
                assignments[name] = assignment
                result[name] = dict(assignment)
                if shape:
                    taken.add(shape)
                changed = True

            if assignments != stored:
                state["assignments"] = assignments
                changed = True
            if not changed:
                raise Unchanged
        return result


def resolve_avatar_assignments(store, profiles, reserved=()):
    needed = []
    reserved = set(reserved)
    for name, ui_meta in sorted(profiles):
        present, shape = canonical_shape(ui_meta)
        if not present:
            needed.append(name)
        elif shape in BOT_IDS:
            reserved.add(shape)
    return store.assign(needed, reserved)
