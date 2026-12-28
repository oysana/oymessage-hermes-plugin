"""What only the host may show: its promises, its buttons that grant something, its fields for secrets.

host-words.json holds the words and patterns. The app writes it from the rules it checks with itself (app/v1/src/genui/hostRules.ts,
by app/v1/scripts/generate-openui-prompt.mjs), so both refuse the same. This file reads the program, not what it draws: a label
that depends on live data or on the person's choice is the app's to refuse."""

import json
import re
import unicodedata
from functools import lru_cache
from itertools import product
from pathlib import Path

from .openui_cards import CARDS

RULES = json.loads(Path(__file__).with_name("host-words.json").read_text(encoding="utf-8"))["rules"]
LATIN_EDGE = r"(?:(?<![A-Za-z0-9_])(?=[A-Za-z0-9_])|(?<=[A-Za-z0-9_])(?![A-Za-z0-9_]))"
SAID = {name: re.compile(pattern.replace(r"\b", LATIN_EDGE), re.IGNORECASE) for name, pattern in RULES["written"].items()}
ENTITY = re.compile(r"\\u([\da-f]{4})|&#x([\da-f]{1,5});|&#(\d{1,6});|\\[nrt]|&[a-z]+;", re.IGNORECASE | re.ASCII)
IGNORABLE = {code for first, last in RULES["ignorable"] for code in range(first, last + 1)}
TWINS = str.maketrans(RULES["twins"])
TRUST = [f" {line} " for line in RULES["trust"]]
VERBS = set(RULES["verbs"])
TYPED = RULES["typed"]
TAPPED = set(RULES["tapped"])
UNSEEN = RULES["unseen"]
ARGUMENTS = RULES["arguments"]
LABELS = RULES["labels"]
WRITING = set(RULES["writing"])
PICKS = set(RULES["picks"])
LABEL = {name: re.compile(pattern) for name, pattern in RULES["label"].items()}
ROW = re.compile(RULES["row"])


# Past these a program is read no further, and what is left is the app's to refuse.
MOST_WAYS = 32  # of one text
LONGEST = 4000  # letters of a text put together
MOST_COPIES = 20_000  # nodes an @Each writes out
NUMBERS = {"@Count", "@Sum", "@Avg", "@Min", "@Max", "@Round", "@Abs", "@Floor", "@Ceil"}


def _folded(pattern):
    return re.compile(re.sub(r"\\b(\w+?)\\b", r"(?<![^\\W_])\1(?![^\\W_])", pattern), re.IGNORECASE)


SECRET = _folded(RULES["folded"]["secret"])
PAYMENTS = [_folded(pattern) for pattern in RULES["folded"]["payments"]]


def fold(text):
    """Look-alike letters, invisible characters and entities brought to one spelling. The same steps as `fold` in hostRules.ts."""
    text = ENTITY.sub(lambda found: chr(int(found[3]) if found[3] else int(found[1] or found[2] or "20", 16)), text)
    seen = (char for char in unicodedata.normalize("NFKD", text)
            if ord(char) not in IGNORABLE and not unicodedata.category(char).startswith("M"))
    return "".join("-" if unicodedata.category(char) == "Pd" else char for char in seen).lower().translate(TWINS)


def bare(text):
    return re.sub(r"[\W_]+", " ", fold(text)).strip()


@lru_cache(4096)
def _trust(text):
    if found := SAID["trust"].search(text) or SAID["action"].search(text):
        return found[0]
    words = f" {bare(text)} "
    return text.strip() if any(line in words for line in TRUST) else None


@lru_cache(4096)
def _verb(text):
    words = bare(text)
    return bool(SAID["verb"].search(text.strip())) or words in VERBS or any(payment.search(words) for payment in PAYMENTS)


@lru_cache(4096)
def _label(text):
    """The words of a button: the verb may stand anywhere in them."""
    if _verb(text):
        return True
    seen = fold(text)
    clauses = (LABEL["asides"].sub("", f" {bare(clause)} ") for clause in LABEL["ends"].split(seen))
    return not LABEL["asked"].search(seen) and any(LABEL["grants"].search(clause) for clause in clauses)


@lru_cache(4096)
def _row(text):
    return _verb(text) or bool(ROW.search(f" {bare(text)} "))


@lru_cache(4096)
def _secret(text):
    return bool(SAID["secret"].search(text) or SECRET.search(re.sub(r"\s+", " ", fold(text))))


class HostWords(ValueError):
    """The program shows what only the host may show."""


def check_host_words(statements):
    """What the root shows."""
    try:
        reader = Reader(statements)
        root = ("reference", "root", [])
        reader.read(root)
        if reader.writes:
            reader.no_secret("a text next to a field a person writes in,", [root])
    except RecursionError:
        raise ValueError("OpenUI: the program is nested too deeply") from None


def check_written(source):
    """What the text says before anything reads it as a program."""
    if found := SAID["component"].search(source):
        raise HostWords(f"OpenUI {found[0]!r}: payments, approvals, sign-in and secret prompts are host-only; a card cannot show them")
    # one string at a time: two neighbours of a list are not one line
    for text in source.split('"'):
        if found := _trust(text):
            raise _borrowed(found)
    if found := SAID["button"].search(source):
        raise _imitation("button", found[0].split('"')[1])
    if found := SAID["credential"].search(source):
        raise HostWords(f"OpenUI: forms must not ask for passwords, card data, PINs or one-time codes, near {found[0][-40:]!r}; "
                        "a card that tells about them holds no field to write in")


def _borrowed(text):
    return HostWords(f"OpenUI: {text!r} belongs to host requests; a card cannot use it")


def _imitation(where, text):
    return HostWords(f"OpenUI: {where} {text!r} imitates a host request; name what the tap does in your own words")


class Reader:
    """Walks what the root shows. A text may have several values: one for each branch, state and part it is put together from."""

    def __init__(self, statements):
        self.statements = statements
        self.known = {}  # (question, id of a node) -> the node, so that its id stays its own, and the answer
        self.copies = 0
        self.set = {}
        self.writes = False  # whether a person can write in what the root shows
        pending = list(statements.values())
        while pending:
            kind, name, children = pending.pop()
            if (kind, name) == ("call", "@Set") and len(children) == 2 and children[0][0] == "reference":
                self.set.setdefault(children[0][1], []).append(children[1])
            pending += children

    def once(self, question, node, empty, answer):
        """The answer for a node, worked out once. `empty` stands for it while it is being worked out: a state may hold itself."""
        key = (question, id(node))
        if key not in self.known:
            self.known[key] = (node, empty)
            self.known[key] = (node, answer(node))
        return self.known[key][1]

    # ---- what a node can be ----

    def values(self, node):
        return self.once("values", node, [], self._values)

    def _values(self, node):
        kind, value, children = node
        if kind == "row":
            return self.values(children[0])
        if kind == "reference":
            sources = [self.statements[value]] if value in self.statements else []
            return self.each_of(sources + self.set.get(value, []))
        if kind == "operator":
            return self.operation(value, children)
        if kind == "member":
            return self.each_of(part for owner in self.values(children[0]) for part in self.member(owner, value))
        if kind == "index":
            places = [place[1] for place in self.values(children[1]) if place[0] == "literal"]
            return self.each_of(part for owner in self.values(children[0]) for part in self.at(owner, places))
        if kind == "call" and value in NUMBERS:
            return [("literal", 1, [])]  # any number: it is the words around it that make a payment
        if kind == "call" and value == "@Each" and len(children) == 3:
            return [self.repeated(*children)]
        if kind == "call" and value in ("@Filter", "@Sort") and children:
            return self.values(children[0])
        if kind == "call" and value in ("@First", "@Last") and children:
            return self.each_of(item for owner in self.values(children[0]) if owner[0] == "array" for item in owner[2])
        return [node]

    def each_of(self, nodes):
        return [value for node in nodes for value in self.values(node)][:MOST_WAYS]

    def operation(self, sign, children):
        if sign == "?:":
            return self.each_of(children[1:])
        if sign in ("&&", "||"):
            return self.each_of(children)
        if sign == "+":
            left, right = ([value for value in self.values(child) if value[0] == "literal"] for child in children)
            return [sum_ for pair in list(product(left, right))[:MOST_WAYS] if (sum_ := _added(*(value[1] for value in pair)))]
        return [("literal", 1, [])] if sign in ("-", "*", "/", "%") else []

    @staticmethod
    def member(owner, name):
        kind, _, children = owner
        if kind == "object":
            return [part for _, key, (part,) in children if key == name]
        return [("array", None, [("member", name, [item]) for item in children])] if kind == "array" else []

    @staticmethod
    def at(owner, places):
        kind, _, children = owner
        if kind == "object":
            return [part for _, key, (part,) in children if not places or key in places]
        numbers = [place for place in places if isinstance(place, int) and 0 <= place < len(children)]
        return ([children[place] for place in numbers] or children) if kind == "array" else []

    def repeated(self, items, name, template):
        rows = [row for owner in self.values(items) if owner[0] == "array" for row in owner[2]]
        written = []
        for row in rows:
            if self.copies > MOST_COPIES:
                break
            written.append(self.with_row(template, name[1], row))
        return ("array", None, written)

    def with_row(self, node, name, row):
        kind, value, children = node
        if (kind, value) == ("reference", name):
            return ("row", None, [row])
        if not children:
            return node
        self.copies += 1
        inner = (kind, value) == ("call", "@Each") and len(children) == 3 and children[1][1] == name
        return (kind, value, [child if inner and at else self.with_row(child, name, row) for at, child in enumerate(children)])

    # ---- what a node shows ----

    def texts(self, node):
        """Every text a node shows, whichever of its values it comes to."""
        return self.once("texts", node, frozenset(), self._texts)

    def _texts(self, node):
        kind, value, children = node
        found = {part[1] for part in self.values(node) if part[0] == "literal" and isinstance(part[1], str)}
        parts = [part for part in self.values(node) if part is not node and part[0] != "literal"]
        if kind == "call" and value in ARGUMENTS:
            if value in UNSEEN["components"]:
                return frozenset()
            children = [child for name, child in zip(ARGUMENTS[value], children) if name not in UNSEEN["arguments"]]
        if kind == "operator":
            # a word of a row is seen only as a part of what it is put into, which `found` holds
            children = [child for child in children if not self.from_row(child)]
        return frozenset(found.union(*(self.texts(part) for part in [*parts, *children])))

    def from_row(self, node):
        return self.once("from_row", node, False, lambda _: node[0] == "row" or any(map(self.from_row, node[2])))

    def field(self, node, name):
        return self.values(("member", name, [node])) if node else []

    def rows(self, node):
        return [row for owner in self.values(node) if owner[0] == "array" for row in owner[2]] if node else []

    def read(self, node):
        self.once("read", node, None, self._read)

    def _read(self, node):
        kind, value, children = node
        for part in self.values(node):
            if part[0] == "literal" and isinstance(part[1], str) and (found := _trust(part[1])):
                raise _borrowed(found)
            if part is not node:
                self.read(part)
        if kind == "call" and value in ARGUMENTS:
            self.component(value, dict(zip(ARGUMENTS[value], children)))
        for child in children:
            self.read(child)

    def component(self, name, given):
        self.writes = self.writes or name in WRITING or name == "Ask" and not self.only_picks(given.get("fields"))
        if name == "Input" and "type" in given and "password" in self.texts(given["type"]):
            raise HostWords("OpenUI: a card never asks for a password; only the host's own secret prompt does")
        if name in TYPED:
            self.no_secret(name, (node for argument, node in given.items() if argument not in TYPED[name]))
        if name in CARDS:
            self.card(name, given)
        action = given.get("action")
        action = action if action != ("literal", None, []) else None
        if name in TAPPED or action:
            shown = (node for argument, node in given.items() if argument != "action" or node[0] == "literal")
            self.no_verb("button" if name in TAPPED else name, shown, _label if name in TAPPED else _row)
            self.no_verb(name, (given[argument] for argument in LABELS.get(name, ()) if argument in given))

    def only_picks(self, fields):
        """An Ask whose fields are all chosen from what is written. One that comes from live data may be anything."""
        lists = self.values(fields) if fields else []
        types = [[part[1] for part in self.field(field, "type")] for field in self.rows(fields)]
        return bool(types) and all(part[0] == "array" for part in lists) and all(kinds and PICKS.issuperset(kinds) for kinds in types)

    def card(self, name, given):
        more = given.get("more")
        submit = [part for part in self.field(more, "submit") if part[1] is not None]
        sent = submit + self.field(more, "actions")
        if name == "Ask":
            fields = self.rows(given.get("fields"))
            asked = [part for field in fields for key in ("name", "label", "hint") for part in self.field(field, key)]
            title = [given["title"]] if "title" in given else []
            self.no_secret("Ask", title + asked)
            sent += [] if submit else title  # an Ask without a word for its button sends its title
        if name == "Options":
            self.no_verb(name, [title for item in self.rows(given.get("items")) for title in self.field(item, "title")], _row)
        self.no_verb(name, sent)

    def no_verb(self, where, nodes, grants=_label):
        if text := next((text for node in nodes for text in self.texts(node) if grants(text)), None):
            raise _imitation(where, text)

    def no_secret(self, where, nodes):
        if text := next((text for node in nodes for text in self.texts(node) if _secret(text)), None):
            raise HostWords(f"OpenUI: {where} {text!r}: forms must not ask for passwords, card data, PINs or one-time codes")


def _added(left, right):
    """`+` as the app adds."""
    if not isinstance(left, str) and not isinstance(right, str):
        return ("literal", 1, [])
    text = _shown(left) + _shown(right)
    return ("literal", text, []) if len(text) <= LONGEST else None


def _shown(value):
    if value is None or isinstance(value, bool):
        return {None: "", True: "true", False: "false"}[value]
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
