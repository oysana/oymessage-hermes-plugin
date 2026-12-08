"""Strict validation of the OpenUI Lang accepted by OyMessage: Home panels and chat cards (oy_present)."""

import json
import re
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

# openuiChatLibrary from @openuidev/react-ui 0.20.1. Keep in sync with app/v1.
COMPONENTS = set("""
Card CardHeader TextContent MarkDownRenderer Callout TextCallout Image ImageBlock ImageGallery
CodeBlock Separator Table Col BarChart LineChart AreaChart RadarChart HorizontalBarChart
Series PieChart RadialChart SingleStackedBarChart Slice ScatterChart ScatterSeries Point
Form FormControl Label Input TextArea Select SelectItem DatePicker Slider CheckBoxGroup
CheckBoxItem RadioGroup RadioItem SwitchGroup SwitchItem Button Buttons ListBlock ListItem
FollowUpBlock FollowUpItem SectionBlock SectionItem Tabs TabItem Accordion AccordionItem
Steps StepsItem Carousel TagBlock Tag EntityList InlineHeader Icon IconButton EditableTable
ChipItem Chips OptionCard OptionCards Text BoldText IconText ImageText ImageTextLarge
MetricIndicatorInline MetricIndicatorWithStrikethrough SnippetCardItem SnippetCardBlock
OverviewCardItem OverviewCardBlock ContextCardItem ContextCardBlock CompositeCardItem
CompositeCardBlock VisualCardItem VisualCardBlock
""".split())

BUILTINS = set("""
Count Sum Avg Min Max First Last Filter Sort Round Abs Floor Ceil Each
Set Reset ToAssistant OpenUrl
""".split())
OPERATORS = {
    "||": 1, "&&": 2, "==": 3, "!=": 3, ">": 4, "<": 4, ">=": 4, "<=": 4,
    "+": 5, "-": 5, "*": 6, "/": 6, "%": 6,
}
TOKEN = re.compile(
    r'(?P<space>[ \t\r]+|(?:#|//)[^\n]*)|(?P<newline>\n)|(?P<string>"(?:[^"\\\x00-\x1f]|\\[^\n])*")'
    r'|(?P<number>(?:\d+(?:\.\d+)?)(?:[eE][+-]?\d+)?)'
    r'|(?P<name>[$@]?[a-zA-Z_][a-zA-Z_0-9]*)'
    r'|(?P<symbol>==|!=|<=|>=|&&|\|\||[()\[\]{},:.=?+*/%<>!-])'
)
LITERALS = {"true": True, "false": False, "null": None}


def canonical_strings(source):
    """Model-written single-quoted strings become the double-quoted strings OpenUI Lang defines.

    The boundary accepts the common slip; what it stores and hands to the browser is still canonical OpenUI.
    Apostrophes inside double-quoted strings and unmatched single quotes are untouched, so they keep their real error.
    """
    out = []
    index = 0
    while index < len(source):
        char = source[index]
        if char == '"':
            end = index + 1
            while end < len(source):
                if source[end] == "\\":
                    end += 2
                elif source[end] == '"':
                    end += 1
                    break
                else:
                    end += 1
            out.append(source[index:end])
            index = end
            continue
        if char != "'":
            out.append(char)
            index += 1
            continue
        end = index + 1
        value = []
        closed = False
        valid = True
        while end < len(source):
            current = source[end]
            if current in "\r\n":
                break
            if current == "'":
                closed = True
                end += 1
                break
            if current != "\\":
                value.append(current)
                end += 1
                continue
            end += 1
            if end >= len(source) or source[end] in "\r\n":
                break
            escaped = source[end]
            simple = {"'": "'", '"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
            if escaped in simple:
                value.append(simple[escaped])
                end += 1
            elif escaped == "u" and end + 4 < len(source) and re.fullmatch(r"[0-9a-fA-F]{4}", source[end + 1:end + 5]):
                value.append(chr(int(source[end + 1:end + 5], 16)))
                end += 5
            else:
                valid = False
                break
        if closed and valid:
            out.append(json.dumps("".join(value), ensure_ascii=False))
            index = end
        else:
            out.append(char)
            index += 1
    return "".join(out)


class Parser:
    def __init__(self, source):
        self.tokens = []
        self.index = 0
        self.depth = 0
        self.line = 1
        pos = 0
        for match in TOKEN.finditer(source):
            if match.start() != pos:
                if source.startswith("\\n", pos):
                    raise ValueError(f"OpenUI line {self.line}: literal \\n outside a string; write real line breaks, not escaped \\n")
                raise ValueError(f"OpenUI line {self.line}: invalid token")
            kind, value = match.lastgroup, match[0]
            if kind != "space":
                self.tokens.append((kind, value, self.line))
            self.line += kind == "newline"
            pos = match.end()
        if pos != len(source):
            if source.startswith("\\n", pos):
                raise ValueError(f"OpenUI line {self.line}: literal \\n outside a string; write real line breaks, not escaped \\n")
            raise ValueError(f"OpenUI line {self.line}: invalid token")
        self.tokens.append(("eof", "", self.line))

    def peek(self):
        return self.tokens[self.index][:2]

    def take(self):
        kind, value, _ = self.tokens[self.index]
        if kind == "eof":
            self.fail("unexpected end of program")
        self.index += 1
        return kind, value

    def accept(self, symbol):
        if self.peek()[1] == symbol:
            self.take()
            return True
        return False

    def expect(self, symbol):
        if not self.accept(symbol):
            self.fail(f"expected {symbol!r}")

    def fail(self, message):
        raise ValueError(f"OpenUI line {self.tokens[self.index][2]}: {message}")

    def newlines(self):
        while self.accept("\n"):
            pass

    def statements(self):
        statements = {}
        self.newlines()
        while self.peek()[0] != "eof":
            kind, name = self.take()
            if kind != "name" or name.startswith("@") or name in LITERALS:
                self.fail("expected a statement name")
            self.expect("=")
            if name in statements:
                self.fail(f"duplicate statement {name!r}")
            statements[name] = self.expression()
            if self.peek()[0] != "eof":
                self.expect("\n")
                self.newlines()
        return statements

    def expression(self, precedence=0):
        self.depth += 1
        if self.depth > 48:
            self.fail("expression is too deeply nested")
        kind, value = self.take()
        left = self.prefix(kind, value)
        while True:
            symbol = self.peek()[1]
            if symbol == ".":
                self.take()
                kind, field = self.take()
                if kind != "name" or field.startswith(("$", "@")):
                    self.fail("expected a field name")
                left = ("member", field, [left])
            elif symbol == "[":
                self.take()
                index = self.expression()
                self.expect("]")
                left = ("index", None, [left, index])
            elif symbol in OPERATORS and OPERATORS[symbol] >= precedence:
                self.take()
                right = self.expression(OPERATORS[symbol] + 1)
                left = ("operator", symbol, [left, right])
            elif precedence == 0 and self.accept("?"):
                yes = self.expression()
                self.expect(":")
                left = ("operator", "?:", [left, yes, self.expression()])
            else:
                break
        self.depth -= 1
        return left

    def prefix(self, kind, value):
        if kind in {"string", "number"}:
            return ("literal", json.loads(value), [])
        if kind == "name":
            if value in LITERALS:
                return ("literal", LITERALS[value], [])
            if self.accept("("):
                return ("call", value, self.sequence(")", self.expression))
            if not value.startswith("@"):
                return ("reference", value, [])
        if value in {"-", "!"}:
            return ("operator", value, [self.expression(7)])
        if value == "(":
            inner = self.expression()
            self.expect(")")
            return inner
        if value == "[":
            return ("array", None, self.sequence("]", self.expression))
        if value == "{":
            return ("object", None, self.sequence("}", self.property))
        self.fail("expected an expression")

    def property(self):
        kind, key = self.take()
        if kind == "string":
            key = json.loads(key)
        elif kind != "name" or key.startswith(("$", "@")):
            self.fail("expected an object key")
        self.expect(":")
        return ("property", key, [self.expression()])

    def sequence(self, closing, parse_item):
        values = []
        self.newlines()
        while not self.accept(closing):
            values.append(parse_item())
            self.newlines()
            if self.accept(closing):
                break
            if self.peek()[1] == ":":
                self.fail("arguments are positional: write the value alone, without a name and ':'")
            self.expect(",")
            self.newlines()
        return values


def validate_program(program, grants, check_call=None):
    check_call = check_call or validate_call
    statements = Parser(program).statements()
    root = statements.get("root")
    if root is None or root[:2] != ("call", "Card"):
        raise ValueError("OpenUI requires a root = Card(...) statement")

    if not 1 <= len(root[2]) <= 2 or root[2][0][0] not in {"array", "reference"}:
        raise ValueError("OpenUI Card requires a children array")

    references = {}
    for name, node in statements.items():
        dependencies = set()
        pending = [(node, set())]
        while pending:
            current, locals_ = pending.pop()
            kind, value, children = current
            if kind == "reference" and value not in locals_:
                dependencies.add(value)
            if kind == "call":
                check_call(current, node, grants)
                if value == "@Each" and len(children) == 3:
                    name_kind, name, _ = children[1]
                    if name_kind in {"reference", "literal"} and isinstance(name, str):
                        pending += [(children[0], locals_), (children[2], locals_ | {name})]
                        continue
            pending.extend((child, locals_) for child in children)
        if missing := dependencies - statements.keys():
            raise ValueError(f"OpenUI unresolved reference {min(missing)!r}")
        references[name] = dependencies

    try:
        TopologicalSorter(references).prepare()
    except CycleError as exc:
        raise ValueError("OpenUI contains a circular reference") from exc
    return statements


def validate_call(call, statement, grants):
    _, name, args = call
    if name == "Query":
        if call is not statement or not 3 <= len(args) <= 4:
            raise ValueError("OpenUI Query must be a statement with 3 or 4 arguments")
        if args[0][0] != "literal" or not isinstance(args[0][1], str):
            raise ValueError("OpenUI Query requires a literal source name")
        if args[0][1] not in grants:
            raise ValueError(f"OpenUI Query source {args[0][1]!r} has no panel grant")
        if args[1][0] != "object" or args[2][0] != "object":
            raise ValueError("OpenUI Query requires object arguments and defaults")
        if len(args) == 4 and (
            args[3][0] != "literal" or type(args[3][1]) is not int or args[3][1] < 1
        ):
            raise ValueError("OpenUI Query refreshSec must be a positive integer")
    elif name == "Mutation" or name == "@Run":
        raise ValueError("OyMessage Home has no enabled mutation tools")
    elif name not in COMPONENTS and name != "Action" and name.removeprefix("@") not in (
        BUILTINS if name.startswith("@") else ()
    ):
        raise ValueError(f"Unknown OpenUI component or action {name!r}")


# ---- chat cards (oy_present) ----

# openuiChatLibrary's own JSON schema, generated with the references by app/v1/scripts/generate-openui-prompt.mjs.
CHAT_SCHEMA = json.loads(Path(__file__).with_name("openui-chat-schema.json").read_text())
CHAT_ACTIONS = {"Action", "@ToAssistant", "@OpenUrl", "@Set", "@Reset"}
CHAT_PROGRAM_LIMIT = 16000

# A card may collect ordinary details. Passwords, card data, PINs and one-time codes are asked only by the host's own
# secret prompt, so a model card never imitates it (the browser keeps its own check in src/genui/authority.ts).
SECRET_FIELD = re.compile(
    r"парол|password|passcode|\bpin\b|пин-?код|cvv|cvc|номер\s+карты|card\s*number|одноразов|one[- ]time|\botp\b|"
    r"код\s+из\s+смс|sms\s+code|seed\s+phrase|сид-?фраз|private\s+key|приватн\w+\s+ключ|api[ _-]?key|"
    r"access\s+token|токен\s+доступа|bearer",
    re.IGNORECASE,
)
HOST_COPY = re.compile(r"защищённый запрос|защищенный запрос|проверено системой|__host:", re.IGNORECASE)
HOST_VERB = re.compile(r"^\s*(?:оплатить|разрешить|передать секрет|войти|pay|allow|approve|sign[ -]?in|log[ -]?in)\s*$", re.IGNORECASE)
HOST_BLOCK = re.compile(
    r"pay|approv|secret|password|credential|sign_?in|log_?in|system_?block|secure_?request|protected_?request|host_?block",
    re.IGNORECASE,
)
# fields a person types into; their name, placeholder, label and hint are checked for secrets
FIELD_TEXT = {
    "FormControl": ("label", "hint"), "Input": ("name", "placeholder"), "TextArea": ("name", "placeholder"),
    "Select": ("name", "placeholder"), "DatePicker": ("name",), "EditableTable": ("name",),
}


def signature(component):
    definition = CHAT_SCHEMA[component]
    required = _required(definition)
    return f"{component}({', '.join(name + ('' if name in required else '?') for name in definition.get('properties', {}))})"


def _required(definition):
    properties = definition.get("properties", {})
    return {name for name in definition.get("required", []) if "default" not in properties.get(name, {})}


def _component_refs(schema):
    """The components a slot accepts, or None when it is not a component slot."""
    options = schema.get("anyOf", [schema])
    names = [option["$ref"].rsplit("/", 1)[-1] for option in options if "$ref" in option]
    return names if names and len(names) == len(options) and "ActionExpression" not in names else None


class ChatCard:
    def __init__(self, statements):
        self.statements = statements
        self.where = "root"

    def fail(self, message):
        raise ValueError(f"OpenUI {self.where}: {message}")

    def resolve(self, node, track=True):
        while node[0] == "reference" and node[1] in self.statements and not node[1].startswith("$"):
            if track:
                self.where = node[1]
            node = self.statements[node[1]]
        return node

    def check(self, node, schema, slot):
        outer = self.where
        node = self.resolve(node)
        try:
            self._check(node, schema, slot)
        finally:
            self.where = outer

    def _check(self, node, schema, slot):
        kind, value, children = node
        if kind in {"reference", "member", "index", "operator"} or (
            kind == "call" and value.startswith("@") and value not in CHAT_ACTIONS
        ):
            return  # state, locals and expressions are evaluated by the renderer
        if "$ref" in schema and schema["$ref"].endswith("/ActionExpression"):
            return self.action(node, slot)
        refs = _component_refs(schema)
        if refs is not None:
            if kind != "call" or value not in CHAT_SCHEMA:
                self.fail(f"{slot} expects {' or '.join(refs[:6])}(...), got {self.describe(node)}")
            if value not in refs:
                hint = "; put buttons inside Buttons([...])" if value == "Button" and "Buttons" in refs else ""
                hint += "; put fields inside Form(name, Buttons([...]), [FormControl(label, input)])" if value in {
                    "Input", "TextArea", "Select", "DatePicker", "FormControl", "OptionCards", "RadioGroup", "CheckBoxGroup"} else ""
                self.fail(f"{value} cannot go in {slot}; it takes {', '.join(refs[:12])}{'…' if len(refs) > 12 else ''}{hint}")
            return self.component(node)
        if "anyOf" in schema:
            errors = []
            for option in schema["anyOf"]:
                try:
                    return self._check(node, option, slot)
                except ValueError as exc:
                    errors.append(str(exc))
            raise ValueError(errors[0])
        if "const" in schema:
            if node != ("literal", schema["const"], []):
                self.fail(f"{slot} must be {json.dumps(schema['const'])}")
            return
        expected = schema.get("type")
        if expected is None:
            return self.scan(node)
        if kind == "literal" and value is None:
            return
        types = expected if isinstance(expected, list) else [expected]
        if kind == "call" and value in CHAT_SCHEMA:
            self.fail(f"{slot} expects {self.typename(schema)}, not a {value}(...) component")
        if "array" in types and kind == "array":
            for item in children:
                self.check(item, schema.get("items", {}), slot)
            return
        if "object" in types and kind == "object":
            properties = schema.get("properties", {})
            keys = {prop[1] for prop in children}
            for _, key, (item,) in children:
                if key in properties:
                    self.check(item, properties[key], f"{slot}.{key}")
                elif schema.get("additionalProperties") is False:
                    self.fail(f"{slot} has an unknown key {key!r}; allowed: {', '.join(properties)}")
                else:
                    self.scan(item)
            if missing := [key for key in schema.get("required", []) if key not in keys and "default" not in properties.get(key, {})]:
                self.fail(f"{slot} needs the key {missing[0]!r}")
            return
        if kind == "literal":
            ok = any(
                (name == "string" and isinstance(value, str))
                or (name in {"number", "integer"} and isinstance(value, (int, float)) and not isinstance(value, bool))
                or (name == "boolean" and isinstance(value, bool))
                for name in types
            )
            if not ok:
                self.fail(f"{slot} expects {self.typename(schema)}, got {json.dumps(value, ensure_ascii=False)}")
            if "enum" in schema and value not in schema["enum"]:
                self.fail(f"{slot} must be one of {', '.join(json.dumps(item) for item in schema['enum'])}, got {json.dumps(value, ensure_ascii=False)}")
            return
        if kind == "call":
            return self.scan(node)  # a builtin such as @Each, Count or Sum computes the value
        self.fail(f"{slot} expects {self.typename(schema)}, got {self.describe(node)}")

    def component(self, node):
        _, name, args = node
        definition = CHAT_SCHEMA[name]
        properties = list(definition.get("properties", {}).items())
        required = _required(definition)
        if len(args) > len(properties):
            self.fail(f"{name} takes at most {len(properties)} arguments, got {len(args)}: {signature(name)}")
        for index, (prop, schema) in enumerate(properties):
            if index >= len(args):
                if prop in required:
                    self.fail(f"{name} is missing {prop!r}: {signature(name)}")
                continue
            self.check(args[index], schema, f"{name} {prop}")
        values = [self.resolve(arg, track=False) for arg in args]
        literal = {prop: value[1] for (prop, _), value in zip(properties, values) if value[0] == "literal"}
        if name == "Input" and literal.get("type") == "password":
            self.fail("a card never asks for a password; only the host's own secret prompt does")
        for prop in FIELD_TEXT.get(name, ()):
            if isinstance(literal.get(prop), str) and SECRET_FIELD.search(literal[prop]):
                self.fail(f"{name} {prop} {literal[prop]!r}: forms must not ask for passwords, card data, PINs or one-time codes")
        if name in {"Button", "IconButton"}:
            label = literal.get("label", literal.get("name"))
            if isinstance(label, str) and HOST_VERB.match(label):
                self.fail(f"button {label!r} imitates a host request; name what the button does in your own words")

    def action(self, node, slot):
        kind, value, children = node
        if kind != "call" or value not in CHAT_ACTIONS:
            self.fail(f"{slot} must be @ToAssistant(\"…\"), @OpenUrl(\"https://…\"), @Set, @Reset or Action([...]), got {self.describe(node)}")
        if value == "Action":
            steps = self.resolve(children[0]) if len(children) == 1 else None
            if steps is None or steps[0] != "array" or not steps[2]:
                self.fail("Action takes one list of steps: Action([@ToAssistant(\"…\")])")
            for step in steps[2]:
                step = self.resolve(step)
                if step[0] != "call" or step[1] not in CHAT_ACTIONS - {"Action"}:
                    self.fail(f"Action steps are @ToAssistant, @OpenUrl, @Set or @Reset, got {self.describe(step)}")
                self.scan(step)
        else:
            self.scan(node)
        if value == "@OpenUrl":
            target = self.resolve(children[0]) if children else None
            if target and target[0] == "literal" and not (isinstance(target[1], str) and re.fullmatch(r"https://[^\s/@]+(?:/\S*)?", target[1])):
                self.fail("@OpenUrl takes an https:// link")

    def scan(self, node):
        """Strings and calls inside values nobody typed: host copy and components are still checked."""
        node = self.resolve(node)
        kind, value, children = node
        if kind == "call" and value in CHAT_SCHEMA:
            return self.component(node)
        for child in children:
            self.check(child, {}, "value") if child[0] != "property" else self.scan(child[2][0])

    @staticmethod
    def typename(schema):
        kind = schema.get("type")
        if "enum" in schema:
            return "one of " + ", ".join(json.dumps(item) for item in schema["enum"])
        names = {"string": "text in quotes", "number": "a number", "integer": "a number", "boolean": "true or false",
                 "array": "a list [...]", "object": "an object {...}"}
        return " or ".join(names.get(item, item) for item in (kind if isinstance(kind, list) else [kind]))

    @staticmethod
    def describe(node):
        kind, value, _ = node
        if kind == "call":
            return f"{value}(...)"
        if kind == "literal":
            return json.dumps(value, ensure_ascii=False)
        return {"array": "a list", "object": "an object"}.get(kind, "an expression")


def _chat_call(call, statement, _grants):
    _, name, _ = call
    if name in {"Query", "Mutation", "@Run"}:
        raise ValueError(f"OpenUI {name}: chat cards hold their data inline; Query, Mutation and @Run are not available")
    if name not in CHAT_SCHEMA and name not in CHAT_ACTIONS and HOST_BLOCK.search(name):
        raise ValueError(f"OpenUI {name}: payments, approvals, sign-in and secret prompts are host-only; a card cannot show them")
    if name.startswith("@") and name not in CHAT_ACTIONS and name.removeprefix("@") not in BUILTINS:
        raise ValueError(f"OpenUI {name}: actions are @ToAssistant, @OpenUrl, @Set and @Reset")
    if name not in CHAT_SCHEMA and name not in CHAT_ACTIONS and not name.startswith("@") and name not in BUILTINS:
        raise ValueError(f"OpenUI unknown component {name!r}; use the components in the oy-genui reference")


def normalize_chat_program(source):
    """The card program the browser renders, or ValueError naming what to fix."""
    if not isinstance(source, str) or not source.strip():
        raise ValueError("openui must be the card program: root = Card([...])")
    text = source.replace("\r\n", "\n").strip()
    fence = re.fullmatch(r"`{3,}\s*(?:openui(?:-lang)?)?[ \t]*\n(.*?)\n?`{3,}", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence[1].strip()
    if len(text) > CHAT_PROGRAM_LIMIT:
        raise ValueError(f"openui is {len(text)} characters; a card holds at most {CHAT_PROGRAM_LIMIT}")
    if match := HOST_COPY.search(text):
        raise ValueError(f"OpenUI: {match[0]!r} belongs to host requests; a card cannot use it")
    text = canonical_strings(text)
    statements = validate_program(text, (), _chat_call)
    ChatCard(statements).check(("reference", "root", []), {"$ref": "#/$defs/Card"}, "root")
    return text
