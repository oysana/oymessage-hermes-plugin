"""Where a program may ask for a picture or open a page.

A picture is asked for without a tap, so an address put together from live data or from what a person writes would carry it to any
site the program names. The app holds a program to the same rule (app/v1/src/genui/addresses.ts), and the places for an address
come from the app's schema through host-words.json."""

from .host_words import RULES

ARGUMENTS = RULES["arguments"]
SLOTS = {**RULES["addresses"]["arguments"], "@OpenUrl": ["url"]}
KEYS = set(RULES["addresses"]["keys"])
ANY = object()
MOST_STEPS = 20_000


class JoinedAddress(ValueError):
    """An address is not written out and not a plain path."""


def check_addresses(statements):
    try:
        Addresses(statements).walk(("reference", "root", []), Scope())
    except RecursionError:
        raise ValueError("OpenUI: the program is nested too deeply") from None


class Scope:
    """What the names of the loops around a node stand for."""

    def __init__(self, items=None, name=None, outer=None):
        self.items, self.name, self.outer, self.read = items, name, outer, set()

    def holder(self, name):
        at = self
        while at and at.name != name:
            at = at.outer
        return at


class Addresses:
    def __init__(self, statements):
        self.statements = statements
        self.top = Scope()
        self.steps = 0
        self.kept = []  # scopes, so that the id of a node read in one stays its own

    def walk(self, node, scope):
        if id(node) in scope.read:
            return
        scope.read.add(id(node))
        self.kept.append(node)
        kind, value, children = node
        if kind == "reference" and not scope.holder(value) and value in self.statements:
            self.walk(self.statements[value], self.top)
        if kind == "call":
            names = ["url"] if value == "@OpenUrl" else ARGUMENTS.get(value, ())
            for name, child in zip(names, children):
                if name in SLOTS.get(value, ()):
                    self.held(f"{value} {name}", child, scope)
            if value == "@Each" and len(children) == 3:
                self.walk(children[0], scope)
                self.walk(children[2], Scope(children[0], children[1][1], scope))
                return
        if kind == "property" and value in KEYS:
            self.held(value, children[0], scope)
        for child in children:
            self.walk(child, scope)

    def held(self, where, node, scope):
        if self.joined(node, [], scope):
            raise JoinedAddress(
                f"OpenUI {where}: an address is written out whole, or it is a plain path into a query result or a loop item, such as "
                "q.items[0].image or item.url; one put together from parts, chosen by a condition or read from a $variable is refused, "
                "because it could carry the person's data to another site")

    def joined(self, node, path, scope):
        """Whether what stands at `path` of a node is anything but a written text or a place in live data."""
        self.steps += 1
        if self.steps > MOST_STEPS:
            return True
        kind, value, children = node
        if kind == "literal":
            return False
        if kind == "reference":
            if loop := scope.holder(value):
                return self.joined(loop.items, [ANY, *path], loop.outer)
            return value.startswith("$") or value in self.statements and self.joined(self.statements[value], path, self.top)
        if kind == "member":
            return self.joined(children[0], [value, *path], scope)
        if kind == "index":
            place = children[1]
            return place[0] != "literal" or self.joined(children[0], [place[1], *path], scope)
        if kind == "array":
            if path and isinstance(path[0], (int, float)):
                return any(self.joined(child, path[1:], scope) for at, child in enumerate(children) if at == path[0])
            rest = path if path and isinstance(path[0], str) else path[1:]  # a name after a list is read from each of its items
            return any(self.joined(child, rest, scope) for child in children)
        if kind == "object":
            return bool(path) and any(self.joined(child, path[1:], scope) for _, key, (child,) in children if path[0] is ANY or key == path[0])
        if kind != "call":
            return True
        if value == "Query":
            return len(children) > 2 and self.joined(children[2], path, self.top)
        if value == "@Each" and len(children) == 3:
            return self.joined(children[2], path if path and isinstance(path[0], str) else path[1:], Scope(children[0], children[1][1], scope))
        if value in ("@Filter", "@Sort") and children:
            return self.joined(children[0], path, scope)
        return value not in ("@First", "@Last") or not children or self.joined(children[0], [ANY, *path], scope)
