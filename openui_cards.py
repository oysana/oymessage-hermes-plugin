"""The twelve cards that say what an answer is. openui-cards.json is the table; the app keeps the same one (genui/vocabulary.ts).

A signature is the arguments in their order. `?` marks an optional one, `[]` a list, `a|b` a closed choice, `text` a
string or a number, `cell` a string, a number or yes/no."""

import json
import re
from datetime import datetime
from pathlib import Path

CARDS = json.loads(Path(__file__).with_name("openui-cards.json").read_text(encoding="utf-8"))
MOMENT = re.compile(r"\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d)?)?")
LINK = re.compile(r"https://[^\s/@]+(?:/\S*)?")
MAX_ACTIONS = 3


def _type(signature):
    if isinstance(signature, dict):
        return {"type": "object", "properties": {name.removesuffix("?"): _type(value) for name, value in signature.items()},
                "required": [name for name in signature if not name.endswith("?")], "additionalProperties": False}
    if isinstance(signature, list):
        return {"type": "array", "items": _type(signature[0])}
    if signature.endswith("[]"):
        return {"type": "array", "items": _type(signature[:-2])}
    if "|" in signature:
        return {"type": "string", "enum": signature.split("|")}
    return {"type": {"text": ["string", "number"], "cell": ["string", "number", "boolean"]}.get(signature, signature)}


CARD_SCHEMA = {name: _type(card["args"]) for name, card in CARDS.items()}


def _shape(signature):
    if isinstance(signature, dict):
        return "{" + ", ".join(name if kind in ("string", "text") else f"{name}: {_shape(kind)}" for name, kind in signature.items()) + "}"
    if isinstance(signature, list):
        return f"[{_shape(signature[0])}]"
    return f"[{_shape(signature[:-2])}]" if signature.endswith("[]") else {"string": "text", "cell": "text or number"}.get(signature, signature)


def card_signature(name):
    args = CARDS[name]["args"]
    return f"{name}({', '.join(arg if kind == 'string' else f'{arg}: {_shape(kind)}' for arg, kind in args.items())})"


def number_hint(name, value):
    """What to write instead of "300 000 ₸" where the card wants the number itself."""
    found = re.fullmatch(r"\D*?(-?\d[\d\s\u00a0\u202f]*(?:[.,]\d+)?)\s*(\D*)", value)
    if not found:
        return ""
    unit = found[2].strip() if "unit?" in CARDS[name]["args"].get("more?", {}) else ""
    return f"; write {re.sub(r'\s', '', found[1]).replace(',', '.')} without quotes" + (f' and the unit once, in more: {{unit: "{unit}"}}' if unit else "")


def misplaced(name, slot, key):
    """Where a key belongs that was written one level off."""
    for arg, kind in CARDS[name]["args"].items():
        if slot != arg and isinstance(kind, list) and isinstance(kind[0], dict) and {key, f"{key}?"} & kind[0].keys():
            return f"; {key!r} goes inside each of {arg}"
        if slot != "more" and arg == "more?" and f"{key}?" in kind:
            return f"; {key!r} goes in more, the last argument"
    return ""


def check_meaning(name, values):
    """The mistakes a type cannot name. `values` holds what is written out; an expression is None."""
    more = values.get("more") or {}
    rows = {key: value for key, value in values.items() if isinstance(value, list)}
    if len(more.get("actions") or []) > MAX_ACTIONS:
        raise ValueError(f"actions holds at most {MAX_ACTIONS} sentences, got {len(more['actions'])}")
    for item in rows.get("items", []):
        for key in ("url", "image"):
            if isinstance((item or {}).get(key), str) and not LINK.fullmatch(item[key]):
                raise ValueError(f"{key} {item[key]!r} must be an https:// link; leave it out when you have none")
    if check := MEANINGS.get(name):
        check(values, more)


def _compare(values, more):
    columns, rows = values.get("columns"), values.get("rows")
    if columns is None or rows is None:
        return
    for number, row in enumerate(rows, 1):
        if row is not None and len(row) != len(columns):
            raise ValueError(f"row {number} has {len(row)} cells and columns has {len(columns)}; the first cell of a row is its name")
    names = [row[0] if row else None for row in rows]
    if more.get("best") is not None and None not in names and more["best"] not in [str(cell) for cell in names]:
        raise ValueError(f"best {more['best']!r} must be the first cell of a row: {', '.join(repr(cell) for cell in names[:6])}")


def _trend(values, _more):
    labels = values.get("labels")
    for line in values.get("series") or []:
        numbers = (line or {}).get("values")
        if labels is not None and numbers is not None and len(numbers) != len(labels):
            raise ValueError(f"series {line.get('name')!r} has {len(numbers)} values and labels has {len(labels)}")


def _agenda(values, _more):
    for event in values.get("events") or []:
        times = {}
        for key in ("start", "end"):
            text = (event or {}).get(key)
            if text is None:
                continue
            try:
                if not MOMENT.fullmatch(text):
                    raise ValueError
                times[key] = datetime.fromisoformat(text)
            except ValueError:
                raise ValueError(f'{key} {text!r} must be "2026-12-26T15:00", or "2026-12-26" for a whole day') from None
        if len(times) == 2 and times["end"] < times["start"]:
            raise ValueError(f"event {event.get('title')!r} ends before it starts")


def _ask(values, _more):
    fields = [field or {} for field in values.get("fields") or []]
    names = [field.get("name") for field in fields if field.get("name") is not None]
    if twice := next((item for item in names if names.count(item) > 1), None):
        raise ValueError(f"two fields share the name {twice!r}")
    for field in fields:
        if field.get("type") in ("choice", "choices") and "options" not in field:
            raise ValueError(f"field {field.get('name')!r} is a {field['type']} and needs options: [\"…\", \"…\"]")


MEANINGS = {"Compare": _compare, "Trend": _trend, "Agenda": _agenda, "Ask": _ask}
