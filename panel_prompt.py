"""What an OyMessage session knows about Home panels before it opens a tool.

Hermes keeps plugin tools behind a search that shows 500 characters of a description and no arguments, so a model often
calls a tool whose shape it never saw. The shapes here come from the table the plugin checks with."""

from .panel_schema import DATA_SHAPES, KINDS, USES
from .present import is_oymessage
from .toolset import missing

SHAPED = [kind for kind in KINDS if kind not in ("program", "app")]
KIND_LINES = "\n".join(
    f"{kind}: {USES[kind]}. spec {KINDS[kind][2]}" + (f", data {DATA_SHAPES[kind]}" if kind in DATA_SHAPES else "") for kind in SHAPED
)
ROLE_PROMPT = """Only the agent with the Oy role makes, changes and deletes panels. oy_panel_list says who it is now, under oy. \
If it is you, you manage the panels of every agent. A teammate may ask you for a panel: decide, and if you agree call oy_panel_upsert once \
with the id it gave, then answer it in one sentence. \
If it is another agent, do not call oy_panel_upsert or oy_panel_delete. Ask that agent once with message_agent and give the full definition: \
id, kind, title, spec, source. Without message_agent tell the person to ask for it in your main chat."""
PANEL_PROMPT = f"""Home (Главная) holds panels. This part is only for a message about Home, or about something to tick, count or write \
down day after day. Every other answer goes the way described in the part about oy_present.
Call oy_panel_list first. For an existing panel call oy_panel_read. Keep its id, item ids and $variable names to preserve progress. \
Only retire history at the user's request. Refresh data with oy_panel_data_put. \
To create or edit a panel call oy_panel_upsert with {{id, kind, title, icon?, spec, data?, source?}}. Take the first kind that fits:
{KIND_LINES}
program: {USES["program"]}. A calculator is a program, not an app. First read the skill oymessage:oy-panels with skill_view.
app: {USES["app"]}. First read the skill oymessage:oy-apps with skill_view.
{{"id": "water", "kind": "habit", "title": "Вода", "icon": "mug", "spec": {{"items": [{{"id": "water", "title": "Вода", "goal": 8, "unit": "стаканов"}}]}}}}
{{"id": "ai-news", "kind": "brief", "title": "Новости ИИ", "spec": {{"topics": ["ИИ"]}}, "source": {{"type": "agent", "cron": "0 8 * * *", \
"prompt": "Три главные новости об ИИ за сутки, со ссылками"}}}}
{ROLE_PROMPT}
source keeps brief, project, facts, program and app fresh. For a custom app grant oy.panel_data and use oy.onData to render updates. OyMessage makes the scheduled job itself, so never make a cron job for a panel. \
When the user tells you what they did, or a number they have now, write it with oy_panel_log. If these tools are not in your tool list, call them through \
tool_call without searching. An error names what to fix: fix it and call again. When a panel is saved, one sentence is enough.
Read oymessage:oy-artifacts before creating or updating documents or pages. Only the host can present approvals, payments, sign-in and secret prompts."""


def prompt_section(info) -> str:
    return PANEL_PROMPT if is_oymessage(info) and not missing() else ""
