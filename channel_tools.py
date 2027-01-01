"""Keep the shared CLI tool catalog out of other clients' provider requests."""

import re

from .delivery import SECTIONS
from .present import OYMESSAGE_CLIENT, from_app, present, render_card
from .toolset import missing

_SECTION = re.compile(
    r"\noymessage tools \((\d+)\):((?:\n- oy_\w+(?:: [^\n]*)?)+|\noy_\w+(?:, oy_\w+)*)"
    r"|\noymessage \((\d+) tools — names not listed; discover via `\w+`\)"
)


def _catalog(description, owned, hidden):
    section = _SECTION.search(description)
    total = re.match(r"Search (\d+) additional tools\b", description)
    if not section or not total:
        return description
    count = int(section[1] or section[3])
    if count > int(total[1]):
        return description
    block = ""
    if section[3]:
        if count != len(owned):
            return description
        kept = sorted(owned - hidden)
        if kept:
            block = f"\noymessage tools ({len(kept)}):\n" + ", ".join(kept)
    else:
        full = section[2].startswith("\n- ")
        rows = section[2].splitlines()[1:] if full else section[2].strip().split(", ")
        names = [row.removeprefix("- ").partition(":")[0] for row in rows]
        if len(names) != count or not owned.issuperset(names):
            return description
        kept = [row for name, row in zip(names, rows) if name not in hidden]
        if kept:
            block = f"\noymessage tools ({len(kept)}):\n" + ("\n" if full else ", ").join(kept)
    return (description[:total.start(1)] + str(int(total[1]) - count + len(kept))
            + description[total.end(1):section.start()] + block + description[section.end():])


def _system(request, transform):
    """Edit only system content on the outgoing copy, preserving provider cache markers."""
    for field in ("input", "messages"):
        messages = request.get(field)
        if not isinstance(messages, list):
            continue
        for index, item in enumerate(messages):
            if not isinstance(item, dict):
                break
            if item.get("type") == "compaction":
                continue
            if item.get("role") in ("system", "developer") and "content" in item:
                system = {**item, "content": transform(item["content"])}
                request = {**request, field: [*messages[:index], system, *messages[index + 1:]]}
            break
    for field in ("instructions", "system"):
        if isinstance(request.get(field), (str, list)):
            request = {**request, field: transform(request[field])}
    return request


def _continued_request(request):
    if missing():
        return None

    def extend(value):
        if isinstance(value, str):
            text = value
        elif isinstance(value, list):
            text = "\n".join(b["text"] for b in value if isinstance(b, dict) and isinstance(b.get("text"), str))
        else:
            return value
        extra = "\n\n".join(body for mark, body in SECTIONS.items() if mark not in text)
        if not extra:
            return value
        if isinstance(value, list):
            template = next((b for b in value if isinstance(b, dict) and "text" in b), {})
            block = {"text": extra}
            if "type" in template:
                block["type"] = template["type"]
            return [*value, block]
        return value + "\n\n" + extra

    updated = _system(request, extend)
    return {"request": updated} if updated != request else None


def _filter_skills(text, panel):
    if isinstance(text, list):
        return [{**b, "text": _filter_skills(b["text"], panel)} if isinstance(b, dict) and isinstance(b.get("text"), str)
                else b for b in text]
    if not isinstance(text, str) or "oy-" not in text:
        return text

    hidden = {"oy-artifacts", "oy-genui"}
    if not panel:
        hidden.update(("oy-apps", "oy-panels"))

    def visible(name):
        return name.removeprefix("oymessage:") not in hidden

    def clean(match):
        rows = []
        for row in match[1].splitlines():
            group, sep, names = row.partition(" [names only]: ")
            if sep and group in ("  oymessage", "  plugin"):
                kept = [name for name in names.split(", ") if visible(name)]
                if kept:
                    rows.append(group + sep + ", ".join(kept))
                continue
            name = row.strip().removeprefix("- ").partition(": ")[0]
            if visible(name):
                rows.append(row)
        body = "".join(row + "\n" for row in rows)
        body = re.sub(r"(?m)^  (?:oymessage|plugin):\n(?!    - )", "", body)
        return "<available_skills>\n" + body + "</available_skills>"

    filtered = re.sub(r"<available_skills>\n(.*?)</available_skills>", clean, text, flags=re.S)
    if filtered == text or "<available_skills>\n</available_skills>" not in filtered:
        return filtered
    return re.sub(r"(?m)^## Skills\nBefore replying, scan the skills below\.[^\n]*\n"
                  r"If a skill has issues,[^\n]*\nAfter difficult/iterative tasks,[^\n]*\n\n"
                  r"<available_skills>\n</available_skills>\n\n"
                  r"Only proceed without loading a skill if genuinely none are relevant to the task\.(?:\n\n|$)",
                  "", filtered)


def client_tools(owned, *, request, platform="", **_context):
    if platform == "oymessage-panel":
        hidden = {"oy_present"}
    elif platform == "cron":
        hidden = owned - {"oy_panel_data_put"}
    elif from_app(platform):
        return None if platform == OYMESSAGE_CLIENT else _continued_request(request)
    else:
        hidden = owned
    original = request
    request = _system(request, lambda value: _filter_skills(value, platform == "oymessage-panel"))
    config = request.get("toolConfig")
    bedrock = isinstance(config, dict)
    tools = (config if bedrock else request).get("tools")
    if not isinstance(tools, list):
        return {"request": request} if request != original else None
    visible = []
    for tool in tools:
        wrapper = "toolSpec" if bedrock else "function"
        schema = tool.get(wrapper, tool) if isinstance(tool, dict) else None
        if isinstance(schema, dict):
            name = schema.get("name")
            if isinstance(name, str):
                name = name.removeprefix("mcp__")
            if isinstance(name, str) and name in hidden:
                continue
            if name in ("tool_search", "hermes_tool_search") and isinstance(schema.get("description"), str):
                description = _catalog(schema["description"], owned, hidden)
                if description != schema["description"]:
                    schema = {**schema, "description": description}
                    tool = {**tool, wrapper: schema} if wrapper in tool else schema
        visible.append(tool)
    if tools != visible:
        if bedrock:
            return {"request": {**request, "toolConfig": {**config, "tools": visible}}}
        return {"request": {**request, "tools": visible}}
    return {"request": request} if request != original else None


def register_channels(ctx, owned):
    """Deferred tool_call dispatch uses the gateway catalog, not the model's visible schema."""
    from collections import OrderedDict
    from threading import Lock

    grants = OrderedDict()
    lock = Lock()

    def outgoing(*, request, platform="", session_id="", turn_id="", task_id="", **_):
        if session_id and turn_id:
            key = (session_id, task_id or turn_id)
            with lock:
                grants.pop(key, None)
                if from_app(platform) or platform in ("oymessage-panel", "cron"):
                    grants[key] = (turn_id, platform if platform in ("oymessage-panel", "cron") else OYMESSAGE_CLIENT)
                    if len(grants) > 512:
                        grants.popitem(last=False)
        return client_tools(owned, request=request, platform=platform)

    def check(*, tool_name, session_id="", turn_id="", task_id="", **_):
        if tool_name not in owned:
            return None
        with lock:
            turn, source = grants.get((session_id, task_id or turn_id), (None, None))
        if (source is None or turn != turn_id or (source == "cron" and tool_name != "oy_panel_data_put")
                or (tool_name == "oy_present" and source != OYMESSAGE_CLIENT)):
            return {"action": "block", "message": "OyMessage tool unavailable for this turn. Answer in plain text."}
        return None

    def show(args, session_id="", task_id="", **_):
        with lock:
            grant = grants.get((session_id, task_id))
        if grant and grant[1] == OYMESSAGE_CLIENT:
            return render_card(args)
        return present(args)

    ctx.register_middleware("llm_request", outgoing)
    ctx.register_hook("pre_tool_call", check)
    return show
