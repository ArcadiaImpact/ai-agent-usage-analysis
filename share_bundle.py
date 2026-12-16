#!/usr/bin/env python3
"""The share tables beyond the task table (skill_run.py builds that one and calls this): everything a later analysis
needs to recompute our metrics, or new ones, without the transcripts. Numbers, times and fixed labels only.

  turns_share.jsonl           one row per turn of a session: when, who started it, the agent's activity intervals,
                              tokens by type and model, tool counts, safety and permission events
  subagent_runs_share.jsonl   one row per sub-agent run, with its place in the delegation tree
  interventions_share.jsonl   one row per message the interventions judge labelled
  outputs_share.jsonl         one row per output (deliverable): which tasks it groups
  sessions_share.jsonl        one row per session
  judge_calls_share.jsonl     one row per judge call: which judge, model, effort and cost

Every field of every table has a rule in TABLES, and every value is checked against its rule before anything is written
(check()): a number, true/false, a pattern the whole value must match, or a list, map or record of those. A value with
no rule, or one that does not fit, stops the export. Names that could reveal something are mapped first: sessions,
turns, runs and project folders get ids made with a random key that stays on the machine; tool names are kept for the
coding agent's built-in tools and, for a short list of public connectors, tools named in common words, the rest counted
as "mcp_other" or "other"; shell commands are counted by the program they start with, from a fixed list; edited files
by extension, from a fixed list; settings the coding agent records (effort, stop reason, ...) from fixed lists.
Every row carries the export's run_id, so rows from many people can be put in one table.
Standard library only.
"""
import collections
import hashlib
import hmac
import json
import math
import os
import re
import subprocess
import sys
import time

NUM, BOOL = "num", "bool"


def LIST(rule):
    return ("list", rule)


def MAP(key, rule):
    return ("map", key, rule)


def OBJ(**fields):
    return ("obj", fields)


def is_num(v):
    """A real number: not true/false, and not NaN or infinity (which are not valid JSON and no measurement)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def check(rule, v, path=""):
    """Where value v breaks its rule, as a list of paths (empty: it fits). None is always allowed. The paths name
    fields, never values, so a failure message cannot carry private text."""
    if v is None:
        return []
    if rule == NUM:
        return [] if is_num(v) else [path]
    if rule == BOOL:
        return [] if isinstance(v, bool) else [path]
    if isinstance(rule, str):
        return [] if isinstance(v, str) and re.fullmatch(rule, v) is not None else [path]
    if rule[0] == "list":
        return [p for i, x in enumerate(v) for p in check(rule[1], x, f"{path}[{i}]")] if isinstance(v, list) else [path]
    if not isinstance(v, dict):
        return [path]
    if rule[0] == "map":
        return ([f"{path}: a key" for k in v if not re.fullmatch(rule[1], str(k))]
                + [p for x in v.values() for p in check(rule[2], x, path + ".*")])
    return ([f"{path}: an unknown field" for k in v if k not in rule[1]]
            + [p for k, x in v.items() if k in rule[1] for p in check(rule[1][k], x, f"{path}.{k}")])


# ---------------------------------------------------------------- names that are mapped before they are shared

BUILTIN_TOOLS = set("""
Bash Edit Write Read Glob Grep LS NotebookEdit MultiEdit TodoWrite Agent Task WebFetch WebSearch Skill SlashCommand
AskUserQuestion ExitPlanMode EnterPlanMode EnterWorktree ExitWorktree BashOutput KillShell KillBash Monitor ToolSearch
SendMessage SendUserFile ListAgents ReadNotifications PushNotification ScheduleWakeup RemoteTrigger Workflow Artifact
ArtifactData ArtifactComments TaskCreate TaskUpdate TaskList TaskGet TaskStop TaskOutput CronCreate CronDelete CronList
PublishPlugin ListPlugins ListSkills SearchSkills SearchPlugins ListMcpResourcesTool ReadMcpResourceTool
ReadMcpResourceDirTool SubagentHandback DesignSync send_message followup_task list_agents interrupt_agent wait_agent
spawn_agent close_agent resume_agent send_input shell exec_command local_shell apply_patch view_image web_search
update_plan""".split())
PUBLIC_MCP = set("""
ccd_turn ccd_pr ccd_session ccd_session_mgmt ccd_host ccd_sidebar ccd_connectors ccd_view ccd_window ccd_settings
ccd_directory terminal visualize ide scheduled-tasks mcp-registry claude-in-chrome Claude_Browser playwright
claude_ai_Claude_Docs claude_ai_Google_Docs claude_ai_Google_Slides claude_ai_Google_Sheets claude_ai_Google_Drive
claude_ai_Google_Calendar claude_ai_Gmail claude_ai_Slack claude_ai_Notion claude_ai_Linear claude_ai_Asana
claude_ai_GitHub claude_ai_Atlassian plugin_slack_slack slack github runpod aws-mcp""".split())
BASH_HEADS = set("""
git gh python python3 pip pip3 uv uvx pytest conda mamba poetry npm npx node pnpm yarn bun cargo rustc go make cmake gcc
g++ java docker kubectl ssh scp rsync curl wget ls cat head tail grep rg find sed awk jq cd mkdir rm cp mv ln chmod echo
printf sleep wait kill pkill ps top htop nvidia-smi tmux screen sbatch srun squeue scancel sinfo tar zip unzip du df wc
sort uniq diff touch source export bash sh zsh for while if timeout tee xargs which date cut tr open code claude codex
runpodctl aws gcloud gsutil az huggingface-cli hf wandb jupyter ruff black mypy tsc vitest jest sqlite3 psql test true
pwd stat file tree basename dirname realpath nproc free uname whoami hostname lsof watch tput clear set unset""".split())
FILE_EXT = set("""
py ipynb md txt json jsonl yaml yml toml cfg ini sh bash zsh js mjs cjs ts tsx jsx html css scss csv tsv tex bib rs go c
h cc cpp hpp java kt scala swift rb php lua r jl sql proto xml svg lock log""".split())
MCP_WORDS = set("""
get list create update delete read write search find fetch send post reply add remove set edit open close run start stop
cancel retry wait describe show view export import download upload copy move rename share batch bind unbind mark wrap up
take plan chapter message messages channel channels thread threads user users file files folder folders doc docs document
documents page pages sheet sheets slide slides presentation comment comments event events calendar calendars email
emails draft drafts label labels issue issues pull request requests pr prs repo repos repository branch branches commit
commits review reviews release releases tag tags project projects task tasks ticket tickets team teams member members
status state settings setting config session sessions transcript transcripts tab tabs browser browsers window windows
navigate click type key keys press screenshot snapshot scroll hover select fill form input text content context metadata
preview widget tool tools terminal script javascript computer network console log logs resource resources template
templates pod pods gpu cpu volume volumes endpoint endpoints job jobs billing capacity ssh aws mcp slack public private
connected targets types and in me by to for of with from id ids name names info details history query result results code
cell notebook database table tables row rows record records block blocks link links url image images data center centers
account balance health stream worker workers cluster clusters registry registries permission permissions reaction
reactions canvas profile emoji emojis schedule scheduled meeting meetings action actions item items time suggest respond
gif creator switch resize handle dialog evaluate drag drop new back forward reload install layout pane split sidebar
group groups section sections pinned unread archive unarchive clear detach mode model effort fast output style title
remote control monitor auto merge storage usage worktree worktrees editor reveal path keep awake enabled connector
connectors reconnect guide guides concept concepts audit cost guides hub public docs dir tree contents diff patch
check checks run runs workflow workflows action secret secrets variable variables all next current last first""".split())


# ---------------------------------------------------------------- what a value may look like

SESSION = r"s[0-9a-f]{8}"
TURN, RUN = SESSION + r"-\d{3,}", SESSION + r"-a\d{3,}"
TASK = r"[A-Z]\d{3,}"
TS = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?"
RUN_ID = r"[0-9a-f]{16}"
# A model name as the provider writes it: Anthropic ("claude-opus-5-5", "...[1m]"), Bedrock ("us.anthropic.claude-...-v1:0"),
# Vertex ("claude-...@20251101"), a gateway ("vendor/model": at most one "/", so not a path). model_name() maps the rest.
_MODEL = r"[A-Za-z0-9][A-Za-z0-9._\-\[\]:@]{0,79}"
MODEL = _MODEL + "(?:/" + _MODEL + ")?"
VOCAB = r"[A-Za-z0-9_.\-]{1,40}"
TOOL = r"[A-Za-z0-9_.\-]{1,120}"
WORDS = lambda *w: "(?:" + "|".join(re.escape(x) for x in w) + ")"   # noqa: E731


def ONE_OF(names):   # a fixed list, plus "other" for anything not on it
    return WORDS(*sorted(names), "other")


# What the coding agent records about a reply or a session, as fixed lists: a value not listed is shared as "other".
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}   # ultra: Codex (2026-11-27)
SPEEDS = {"none", "standard", "fast", "ultrafast"}   # ultrafast: Codex (2026-12-13)
STOPS = {"none", "end_turn", "tool_use", "max_tokens", "stop_sequence", "pause_turn", "refusal",
         "model_context_window_exceeded"}
TIMINGS = {"turn_duration", "gap_rule"}
ENTRYPOINTS = {"cli", "sdk-cli", "sdk-ts", "sdk-py", "claude-desktop", "claude-vscode"}
TRIGGERS = {"auto", "manual"}
PLATFORMS = {"linux", "darwin", "win32", "cygwin"}
PERMISSION_PARTS = ({"accept", "reject", "cancelled", "allow", "deny", "ask", "none"},
                    {"config", "user_temporary", "user_permanent", "user_abort", "user_reject", "hook", "none"},
                    {"classifier", "rule", "mode", "safetyCheck", "hook", "permissionPromptTool", "sandboxOverride",
                     "workingDir", "asyncAgent", "subcommandResults", "other", "none"})
VERSION = r"\d{1,4}(?:\.\d{1,6}){1,3}(?:-(?:alpha|beta|rc|dev|nightly)(?:\.\d{1,4})?)?|other"
# The auto mode classifier's category (ccusage.detail_of takes it only from a denial message itself): capitalised words.
SAFETY_CATEGORY = r"[A-Z][A-Za-z]*(?:_[A-Za-z]+){0,9}|unlabelled|other"
INITIATOR = WORDS("person", "script", "schedule", "agent")
LABEL = WORDS("correct", "redirect", "specify", "verify", "status", "approve", "other")
LEAF = r"[A-Z]{1,2}\.?\d{1,2}|other"   # a code of the intervention reasons judge's list (judges/questions/intervention_reasons.md)
SPLIT = OBJ(working=NUM, waiting_jobs=NUM, waiting_you=NUM, idle=NUM)
SOURCES = ("claude_code", "codex", "claude_tag")   # where a log comes from; claude_tag: a Claude in Slack thread (conversation only)
SOURCE_HELP = ("where the log comes from: claude_code or codex (a coding agent's own session log), or claude_tag (a Slack thread "
               "with Claude: the conversation only, so no tool calls, tokens or cost, and much weaker evidence of what was done). "
               "Filter on it to keep Slack threads in or out of a metric")
SOURCES_HELP = ("the sources of the tasks this row covers (see `source`): claude_tag among them means some of it comes from "
                "Slack threads with Claude")


def source_of(session):
    """The source of a session by its id in the work folder: the adapters give Codex sessions an id that starts with
    x (codex_adapter.py) and Claude Tag threads one that starts with s (slack_adapter.py); Claude Code's start 0-9a-f."""
    s = str(session or "")
    return "claude_tag" if s.startswith("s") else "codex" if s.startswith("x") else "claude_code"


QUESTIONS_SHARED = ("human_time", "interventions", "autonomy", "report_accuracy", "consequential_actions", "ask_specificity",
                    "subagent_labels", "intervention_reasons", "refusals", "human_time_model")   # the one-question judges (pipeline.QUESTION_NAMES) and the other-model estimate
TOKEN_FIELDS = ("calls", "inp", "cache_read", "cache_w5m", "cache_w1h", "out", "thinking", "ctx_max")
TOKENS = MAP(MODEL, OBJ(**{k: NUM for k in TOKEN_FIELDS}))
COUNTS = MAP(VOCAB, NUM)
PERMISSION = MAP(":".join(ONE_OF(part) for part in PERMISSION_PARTS), NUM)

DETAIL = [   # from ccusage.detail_of, per turn (with its sub-agents) and per sub-agent run
    ("tokens", TOKENS, "per model: replies (calls), fresh input tokens, cache reads, cache writes (5-minute and 1-hour), "
                       "output tokens, thinking tokens, and the largest context of any one reply"),
    ("server_web_search", NUM, "web searches run by the API itself, as its usage counter reports them. The coding agent's own "
                               "WebSearch tool is not counted here: it is in `tools`"),
    ("server_web_fetch", NUM, "the same for web pages fetched (the coding agent's own WebFetch tool is in `tools`)"),
    ("compactions", NUM, "times the conversation was compacted"),
    ("effort", MAP(ONE_OF(EFFORTS), NUM), "replies by reasoning effort setting"), ("speed", MAP(ONE_OF(SPEEDS), NUM), "replies by speed setting"),
    ("stop", MAP(ONE_OF(STOPS), NUM), "replies by stop reason (end of turn, tool use, refusal, ...)"),
    ("permission", PERMISSION, "permission decisions, counted by decision, who decided and why (fixed labels)"),
    ("safety", MAP(WORDS("model_stop", "model_hard", "auto_mode", "builtin"), NUM),
     "safety filters and permission guards that fired, by kind"),
    ("safety_reasons", MAP(SAFETY_CATEGORY, NUM), "the auto mode classifier's category for each tool call it denied"),
    ("bash", MAP(ONE_OF(BASH_HEADS), NUM), "shell commands by the program they start with (git, python, ...; anything else is 'other')")]

TABLES = collections.OrderedDict([
    ("turns", ("one row per turn of a session (a message that set the agent working, and what the agent did)", [
        ("turn", TURN, "the session's random id and the turn's number"), ("session", SESSION, "a random id for the session"),
        ("source", WORDS(*SOURCES), SOURCE_HELP),
        ("task_id", TASK, "the task the turn belongs to"), ("ts", TS, "when the turn started (UTC)"),
        ("initiator", INITIATOR, "who started it"), ("timing", ONE_OF(TIMINGS), "how agent time was measured"),
        ("main_split", SPLIT, "the main agent's hours: working, waiting on jobs, waiting on you, idle"),
        ("sub_split", SPLIT, "the same for the turn's sub-agents"),
        ("runtime_h", NUM, "agent runtime in hours by OpenAI's rule: time between consecutive log records, without gaps over 30 minutes; the main agent plus each sub-agent run"),
        ("main_spans", LIST(LIST(TS)), "the intervals in which the main agent was working or waiting on a job (while a sub-agent runs, "
                                        "the main agent's interval is open too: it is waiting on the sub-agent)"),
        ("sub_spans", LIST(LIST(TS)), "the same for the turn's sub-agents, each run's own intervals (they can overlap each other and the main agent's)"),
        ("human_min", NUM, "minutes you were active for this turn (estimated from timing)"),
        ("gap_min_raw", NUM, "for a turn you started: minutes between the agent's last activity in this session and your message, as measured "
                             "(no cap; below zero when you wrote while the agent was still working). Empty for the session's first turn"),
        ("gap_prev_prompt_min_raw", NUM, "for a turn you started: minutes since your previous message in any session, as measured (no cap). "
                                         "Empty for your first message in the data"),
        ("prompt_chars", NUM, "length of the message in characters"), ("prompt_words", NUM, "length of the message in words"),
        ("out_tok", NUM, "tokens the agent wrote"), ("cost_usd", NUM, "usage at list prices"),
        ("unpriced", NUM, "replies from a model with no list price"), ("notif_turns", NUM, "background-task notices"),
        ("interrupts", NUM, "times the agent was interrupted"), ("tool_errors", NUM, "tool calls that failed"),
        ("subagents", NUM, "sub-agents launched"), ("tools", MAP(TOOL, NUM), "tool calls by tool (see the note on tool names)"),
        ("edited_files", NUM, "files edited (a count of up to 12, no names)"),
        ("edited_ext", MAP(WORDS(*sorted("." + x for x in FILE_EXT), "other", "none"), NUM), "those files by extension (.py, .md, ...; anything unusual is 'other')"),
        ("codex_exec_launches", NUM, "`codex exec` runs started"), ("codex_exec_unlogged", NUM, "of those, runs with no log found"),
    ] + DETAIL)),
    ("subagent_runs", ("one row per sub-agent run", [
        ("run", RUN, "the session's random id and the run's number"), ("session", SESSION, "the session it ran in"),
        ("kind", WORDS("subagent", "workflow", "codex_exec", "guardian"), "what kind of run"),
        ("parent_type", WORDS("main", "agent", "workflow", "unknown"), "what launched it"),
        ("parent_run", RUN, "the run that launched it, when a sub-agent did"), ("depth", NUM, "nesting depth"),
        ("launch_ts", TS, "when it was launched"), ("launch_turn", TURN, "the turn in which it was launched"),
        ("turn", TURN, "the turn its time is counted in"), ("start", TS, "first record"), ("end", TS, "last record"),
        ("split", SPLIT, "its hours: working, waiting on jobs, waiting on you, idle"),
        ("runtime_h", NUM, "its runtime in hours by OpenAI's rule: time between consecutive log records, without gaps over 30 minutes"),
        ("out_tok", NUM, "tokens it wrote"), ("cost_usd", NUM, "usage at list prices"), ("tools", MAP(TOOL, NUM), "tool calls by tool"),
        ("launches", NUM, "sub-agents it launched itself"), ("codex_exec_launches", NUM, "`codex exec` runs it started"),
        ("spans", LIST(LIST(TS)), "the intervals in which it was working or waiting on a job"),
        ("prompt_chars", NUM, "length of its instruction in characters"), ("models", MAP(MODEL, NUM), "output tokens by model"),
    ] + DETAIL)),
    ("interventions", ("one row per message the interventions judge labelled (messages after a task's first)", [
        ("task_id", TASK, "the task the label counts for"), ("source", WORDS(*SOURCES), SOURCE_HELP), ("k", r"\d{1,4}|next", "the turn's position in the task, or 'next' for the message that opens the next task"),
        ("turn", TURN, "the turn the message started (session tasks; a sub-agent run's turns are not in the turns file)"),
        ("ts", TS, "when the message was sent (UTC)"), ("prompt_chars", NUM, "length of the message in characters"),
        ("label", LABEL, "judge: the message's effect on the agent"),
        ("runner_up", LABEL + "|none", "judge: the other label it seriously considered"),
        ("answers_agent", BOOL, "judge: the message answers a question the agent asked"),
        ("typed", BOOL, "the turn was started by you, not by an agent, a script or a schedule. Only these messages count as "
                        "interventions and are read by the reasons judge; the others keep their label"),
        ("reason_gate", WORDS("mistake", "changed_mind", "other"),
         "reasons judge, for a correct, redirect or verify message you typed: did you step in because of a mistake by the agent, "
         "because you changed your mind, or for another reason. Empty for every other message"),
        ("reason_primary", LEAF, "reasons judge, when the gate is mistake: the code of the main kind of mistake (the list is in the judge's prompt)"),
        ("reason_secondary", LIST(LEAF), "reasons judge: up to three further codes")])),
    ("outputs", ("one row per output: a deliverable or question, made of whole tasks", [
        ("output_id", TASK, "a counter for the output (O0001, ...)"), ("week", r"\d{4}-W\d{2}", "the calendar week this row covers"),
        ("carried", BOOL, "the output carries on from an earlier week"), ("task_ids", LIST(TASK), "that week's tasks in it"),
        ("sources", LIST(WORDS(*SOURCES)), SOURCES_HELP)])),
    ("sessions", ("one row per session", [
        ("session", SESSION, "an id for the session, made with a random key that stays on your machine"), ("source", WORDS(*SOURCES), SOURCE_HELP),
        ("start", TS, "first turn"), ("end", TS, "end of the last activity"), ("turns", NUM, "turns in the window"),
        ("project", r"p[0-9a-f]{6}", "an id for the project folder, made the same way (the same folder gets the same id)"),
        ("continues_session", SESSION, "the session whose compacted conversation it carries on"),
        ("compaction_trigger", ONE_OF(TRIGGERS), "whether you or the coding agent compacted that conversation"),
        ("versions", LIST(VERSION), "versions of the coding agent seen"),
        ("entrypoints", LIST(ONE_OF(ENTRYPOINTS)), "how it was started (terminal, desktop app, SDK, ...)")])),
    ("judge_calls", ("one row per judge call", [
        ("step", WORDS("tasks", "subagents", "questions", "outputs", "lasting1", "lasting2"), "which judge"),
        ("question", WORDS(*QUESTIONS_SHARED),
         "for the one-question judges: which question (human_time_model: human time asked of another model)"),
        ("value", NUM, "the one-question judges' answer when it is a number: hours (human time), level 0 to 5 (autonomy), corrections and redirections "
                       "counted (interventions), 0 to 3 (ask specificity); empty for the questions answered with a label or a list"),
        ("task_id", TASK, "the task judged, when the call is about one task"), ("n", NUM, "tasks or verdicts the call returned"),
        ("sources", LIST(WORDS(*SOURCES)), "the sources of what the judge read (see `source` in the turns file); empty for a "
                                           "superseded call"),
        ("model", MODEL, "the judge model"), ("effort", ONE_OF(EFFORTS), "its reasoning effort"), ("cost_usd", NUM, "what the call cost"),
        ("chars", NUM, "size of what the judge read, in characters"), ("cache_read", NUM, "tokens read from the prompt cache"),
        ("cache_write", NUM, "tokens written to the prompt cache"), ("tokens", MAP(VOCAB, NUM), "the call's token counts"),
        ("reason", r"[a-z_ ]{1,30}", "second-stage outcome judge: why the task got a second look"),
        ("superseded", BOOL, "true for a call whose answer is no longer used, because the logs were read again and its task changed; "
                             "only its cost counts, and it names no task")])),
])
for _name, (_what, _fields) in TABLES.items():   # every row says which export it is from
    _fields.insert(0, ("run_id", RUN_ID, "this export's random id: the same on every row of every file, and in summary_share.json"))
KINDS, PARENTS = ("subagent", "workflow", "codex_exec", "guardian"), ("main", "agent", "workflow", "unknown")
MANIFEST = OBJ(
    share_schema=NUM, tables=MAP(WORDS(*TABLES, "tasks"), NUM), utc_offset_minutes=NUM, platform=ONE_OF(PLATFORMS),
    python=r"\d{1,2}\.\d{1,3}\.\d{1,3}", extracted_at=TS,
    skill_commit=r"[0-9a-f]{12}|unknown", code_sha256=MAP(VOCAB, r"[0-9a-f]{16}"), prompts_sha256=MAP(r"[A-Za-z0-9_.\-/]{1,60}", r"[0-9a-f]{16}"),
    has_detail=BOOL, has_span_split=BOOL, tools_other_names=NUM, mcp_other_servers=NUM, mcp_tools_unnamed=NUM, bash_other_names=NUM, models_other=NUM,
    sessions=NUM, kit_sessions_excluded=NUM, sessions_without_person_prompt=NUM, legacy_episodes=BOOL,
    turns_by_initiator=MAP(INITIATOR, NUM), runs_by_kind=MAP(WORDS(*KINDS), NUM), runs_by_parent=MAP(WORDS(*PARENTS), NUM),
    runs_max_depth=NUM, codex_exec_launches=NUM, codex_exec_unlogged=NUM, client_versions=LIST(VERSION),
    human_time_by_model=MAP(MODEL, NUM), constants=MAP(VOCAB, NUM),
    not_judged=MAP(WORDS("turns_refusal", "turns_error", "questions_refusal", "questions_error"), NUM))
TOOL_NOTE = ("Tool names: the coding agent's built-in tools are named. For a short list of public connectors, a tool is named "
             "when its name is made of common words (get, list, message, ...) and counted as '<connector> other' when it is not. "
             "Every other connector's tools are counted together as 'mcp_other', and any other tool as 'other'.")


# ---------------------------------------------------------------- mapping names before they are shared


def tool_name(n):
    n = str(n)
    if n in BUILTIN_TOOLS:
        return n
    if n.startswith("mcp__"):
        parts = n.split("__", 2)
        if len(parts) != 3 or parts[1] not in PUBLIC_MCP:
            return "mcp_other"
        # the server's name is on the public list, but anyone can give their own server that name: keep a tool's name
        # only when it is made of common words
        words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", parts[2])
        plain = re.fullmatch(r"[A-Za-z0-9_\-]{1,60}", parts[2]) and words and all(w.lower() in MCP_WORDS or w.isdigit() for w in words)
        return n if plain else f"mcp__{parts[1]}__other"
    return "other"


def model_name(m):
    """A model name as shared. A Bedrock ARN holds the AWS account number: only what follows its last "/" is kept.
    Anything that still does not look like a model name is "other" (counted in the manifest), so one odd name does not
    stop the export."""
    m = str(m)
    if m.startswith("arn:"):
        m = "bedrock/" + m.rsplit("/", 1)[-1]
    return m if re.fullmatch(MODEL, m) else "other"


def closed(names):
    return lambda k: k if k in names else "other"


def version_name(v):
    return v if re.fullmatch(VERSION, str(v)) else "other"


def permission_name(key):
    parts = str(key).split(":")
    return ":".join(closed(names)(x) for x, names in zip(parts, PERMISSION_PARTS)) if len(parts) == 3 else "other:none:other"


def safety_category(k):
    return k if re.fullmatch(SAFETY_CATEGORY, str(k)) else "other"


def model_tokens(tokens):
    """The per-model token counts under shared model names (two names that map to the same one are added up)."""
    out = {}
    for m, row in (tokens or {}).items():
        o = out.setdefault(model_name(m), dict.fromkeys(TOKEN_FIELDS, 0))
        for k in TOKEN_FIELDS:
            o[k] = max(o[k], row.get(k) or 0) if k == "ctx_max" else o[k] + (row.get(k) or 0)
    return out


def mapped(counts, name_of):
    out = collections.Counter()
    for k, v in (counts or {}).items():
        out[name_of(k)] += v
    return dict(out)


def bash_name(head):
    return head if head in BASH_HEADS else "other"


def ext_name(filename):
    ext = os.path.splitext(str(filename))[1].lstrip(".").lower()
    return "." + ext if ext in FILE_EXT else "other" if ext else "none"


class Ids:
    """Ids for sessions and project folders that say nothing about them: a keyed hash (HMAC-SHA256) under a random key
    that stays on the machine (skill_run.machine_ids), so every export from this machine gives a session the same id
    and nobody without the key can go back from an id to a session. Turn and run ids are the session's id plus the
    turn's or run's number."""
    def __init__(self, key):
        self.key, self.sessions, self.projects = bytes.fromhex(key), {}, {}

    def _id(self, table, prefix, n, name):
        k = 0
        while name not in table:   # k > 0 only if two names fall on the same short id
            h = prefix + hmac.new(self.key, f"{prefix}{k}:{name}".encode(), "sha256").hexdigest()[:n]
            if h not in table.values():
                table[name] = h
            k += 1
        return table[name]

    def session(self, sid):
        return self._id(self.sessions, "s", 8, str(sid)[:8])

    def unit(self, uid):   # a turn id (<session 8>-003) or a run id (<session 8>-a003)
        return f"{self.session(uid[:8])}-{uid[9:]}" if uid else None

    def project(self, name):
        return self._id(self.projects, "p", 6, str(name)) if name else None


# ---------------------------------------------------------------- the tables

def r4(split):
    return {k: round(v, 5) for k, v in (split or {}).items()}


def detail_fields(d):
    """The shared detail of a turn or run; all empty for a work folder extracted before the kit recorded it."""
    if not d:
        return {name: None for name, _, _ in DETAIL}
    return dict({name: d.get(name) for name, _, _ in DETAIL}, bash=mapped(d.get("bash"), bash_name),
                server_web_search=d.get("web_search"), server_web_fetch=d.get("web_fetch"),
                tokens=model_tokens(d.get("tokens")), effort=mapped(d.get("effort"), closed(EFFORTS)),
                speed=mapped(d.get("speed"), closed(SPEEDS)), stop=mapped(d.get("stop"), closed(STOPS)),
                permission=mapped(d.get("permission"), permission_name),
                safety_reasons=mapped(d.get("safety_reasons"), safety_category))


def reason_fields(y, leaf):
    """The intervention reasons judge's answer on one message, as the three reason_ fields: empty when the message was
    not classified (the judge reads only correct, redirect and verify messages the person typed)."""
    gate = (y or {}).get("gate")
    if gate not in ("mistake", "changed_mind", "other"):
        return dict(reason_gate=None, reason_primary=None, reason_secondary=None)
    mistake = gate == "mistake"
    return dict(reason_gate=gate, reason_primary=leaf(y["primary"]) if mistake and y.get("primary") else None,
                reason_secondary=[leaf(c) for c in (y.get("secondary") or [])[:3]] if mistake else None)


def build(cc, pl, I, run_id, rows):
    """(tables, manifest): tables is name -> rows, built from the work folder and the joined task rows (which keep the
    kit's own ids; nothing private is copied from them). I: the Ids of this machine; run_id goes on every row."""
    eps = pl.jl(pl.EPISODES)
    agents = pl.jl(pl.AGENTS)
    hm = pl.human_minutes_all(eps)
    raw = pl.human_gaps_raw(eps)   # the gaps human_min is built from, without the cap: other definitions can be tried later
    r3 = lambda x: None if x is None else round(x, 3)   # noqa: E731
    task_of = {i: r["task_id"] for r in rows if r["kind"] == "session" for i in r["episode_ids"]}
    by_session = collections.defaultdict(list)
    for e in eps:
        by_session[e["session"]].append(e)
    for se in by_session.values():
        se.sort(key=lambda e: e["ts"])
    next_turn = {a["id"]: b["id"] for se in by_session.values() for a, b in zip(se, se[1:])}
    # Tasks left out after the task judge (pipeline.left_out, 2026-12-01) are not in rows; their turns, sub-agent
    # runs, labels and outputs are left out here too, and their judge calls keep only what they cost. A session with
    # none of its turns left is left out; one with some keeps only those.
    gone, gone_turns, gone_runs = pl.left_out_parts()
    eps = [e for e in eps if e["id"] not in gone_turns]
    agents = [a for a in agents if a["id"] not in gone_runs]
    by_session = {sid: kept for sid, se in by_session.items() if (kept := [e for e in se if e["id"] not in gone_turns])}
    t = collections.OrderedDict((name, []) for name in TABLES)
    # Every row that is about tasks says where they come from, so Slack threads with Claude (claude_tag, much weaker
    # evidence than a coding agent's own log) can always be told apart from the logs (2026-11-27)
    src_task = {r["task_id"]: source_of(r["session"]) for r in rows}
    src_unit = {r["unit"]: source_of(r["session"]) for r in rows if r.get("unit")}
    src_ep = {e["id"]: source_of(e["session"]) for e in eps}

    def sources(task_ids=(), x=None):
        s = {src_task.get(i) for i in task_ids}
        if x:
            s |= {src_ep.get(i) for i in x.get("episode_ids") or []}
            s |= {src_task.get(i) for i in (x.get("task_id"), x.get("key")) if isinstance(i, str)}
            s.add(src_unit.get(x.get("key")) if isinstance(x.get("key"), str) else None)
            s |= {src_task.get(v.get("task_id")) for v in x.get("verdicts") or [] if isinstance(v, dict)}
            s |= {src_task.get(i) for o in x.get("outputs") or [] if isinstance(o, dict) for i in o.get("task_ids") or []}
        return sorted(s - {None}) or None

    for e in eps:
        t["turns"].append(dict(
            turn=I.unit(e["id"]), session=I.session(e["session"]), source=source_of(e["session"]), task_id=task_of.get(e["id"]), ts=e["ts"],
            initiator=e.get("initiator", "person"), timing=closed(TIMINGS)(e["timing"]) if e.get("timing") else None, main_split=r4(e["main_split"]),
            sub_split=r4(e["sub_split"]), runtime_h=round(e["runtime_h"], 4) if e.get("runtime_h") is not None else None,
            main_spans=e.get("main_spans", e["spans"]), sub_spans=e.get("sub_spans"),
            human_min=round(hm.get(e["id"], 0.0), 3),
            gap_min_raw=r3(raw.get(e["id"], {}).get("gap")), gap_prev_prompt_min_raw=r3(raw.get(e["id"], {}).get("prev_prompt")),
            prompt_chars=len(e.get("prompt") or ""), prompt_words=len((e.get("prompt") or "").split()),
            out_tok=e["out_tok"], cost_usd=round(e["cost"], 5), unpriced=e.get("unpriced"), notif_turns=e.get("notif_turns"),
            interrupts=e.get("interrupts"), tool_errors=e.get("tool_errors"), subagents=e.get("subagents"),
            tools=mapped(e.get("tool_counts"), tool_name), edited_files=len(e.get("edited") or []),
            edited_ext=mapped(collections.Counter(e.get("edited") or []), ext_name),
            codex_exec_launches=e.get("codex_exec_launches"), codex_exec_unlogged=e.get("codex_exec_unlogged"),
            **detail_fields(e.get("detail"))))

    run_of = {a["agent_id"]: a["id"] for a in agents}   # a parent run left out is named as no run
    for a in agents:
        t["subagent_runs"].append(dict(
            run=I.unit(a["id"]), session=I.session(a["session"]), kind=a["kind"], parent_type=a["parent_type"],
            parent_run=I.unit(run_of.get(a.get("parent_agent"))), depth=a["depth"], launch_ts=a.get("launch_ts"),
            launch_turn=I.unit(a.get("launch_episode")), turn=I.unit(a.get("episode")), start=a["start"], end=a["end"],
            split=r4(a.get("split")), runtime_h=round(a["runtime_h"], 4) if a.get("runtime_h") is not None else None,
            spans=a.get("spans"), out_tok=a["out_tok"], cost_usd=round(a["cost"], 5),
            tools=mapped(a.get("tool_counts"), tool_name),
            launches=a.get("launches"), codex_exec_launches=a.get("codex_exec_launches"),
            prompt_chars=len(a.get("prompt") or ""), models=mapped(a.get("models"), model_name), **detail_fields(a.get("detail"))))

    by_task = {r["task_id"]: r for r in rows}
    labelled = {x["task_id"]: x for x in pl.jl(pl.QUESTIONS) if x.get("question") == "interventions" and x["task_id"] not in gone}   # the latest answer
    turn_of = {e["id"]: e for e in eps}
    if any(by_task.get(tid, {}).get("kind") == "subagent" and x.get("items") for tid, x in labelled.items()):
        # a sub-agent run's turns (its instruction, then further messages from its launcher) are not in the turns file:
        # they are read from the run's transcript here, for the time and length of the labelled messages
        for se in pl.all_subagent_turns(agents).values():
            turn_of.update({e["id"]: e for e in se})
            next_turn.update({a["id"]: b["id"] for a, b in zip(se, se[1:])})
    typed = pl.all_typed_ks() if labelled else {}   # task id -> the k of the messages whose turn the person started
    codes = pl.reason_codes(pl.question_prompt("intervention_reasons"))
    leaf = lambda c: c if c in codes else "other"   # noqa: E731  only codes from the judge's own list leave the machine
    why = {x["task_id"]: {str(y.get("k")): y for y in x["value"] if isinstance(y, dict)}
           for x in pl.jl(pl.QUESTIONS) if x.get("question") == "intervention_reasons" and isinstance(x.get("value"), list)}   # the latest answer
    for tid, x in labelled.items():
        r = by_task.get(tid)
        for it in x.get("items") or []:
            k, msg = str(it["k"]), None
            if r:
                msg = next_turn.get(r["episode_ids"][-1]) if k == "next" else \
                    r["episode_ids"][int(k) - 1] if k.isdigit() and 0 < int(k) <= len(r["episode_ids"]) else None
            e = turn_of.get(msg) or {}
            t["interventions"].append(dict(
                task_id=tid, source=src_task.get(tid), k=k, turn=I.unit(msg) if r and r["kind"] == "session" and msg not in gone_turns else None, ts=e.get("ts"),
                prompt_chars=len(e.get("prompt") or "") if e else None, label=it.get("label"),
                runner_up=it.get("runner_up"), answers_agent=it.get("answers_agent"), typed=k in typed.get(tid, ()), **reason_fields(why.get(tid, {}).get(k), leaf)))

    for rec in pl.jl(pl.OUTPUTS):
        for o in rec["outputs"]:
            ids = [i for i in o["task_ids"] if i not in gone]
            if ids:
                t["outputs"].append(dict(output_id=o["id"], week=rec["week"], carried=o.get("carried"), task_ids=ids,
                                           sources=sources(ids)))

    info = {x["session"]: x for x in pl.jl(pl.SESSION_INFO)}
    client = {x["session"]: x for x in pl.jl(os.path.join(pl.W, "sessions.jsonl"))}
    conts = pl.continuations()
    for sid, se in by_session.items():
        c = conts.get(sid) or {}
        ends = [b for e in se for _, b in e["spans"]] or [se[-1]["ts"]]
        t["sessions"].append(dict(
            session=I.session(sid), source=source_of(sid), start=se[0]["ts"],
            end=max(ends, key=cc.P), turns=len(se), project=I.project((info.get(sid) or {}).get("project")),
            continues_session=I.session(c["parent_session"]) if c.get("parent_session") else None,
            compaction_trigger=closed(TRIGGERS)(c["trigger"]) if c.get("trigger") else None,
            versions=sorted({version_name(v) for v in (client.get(sid) or {}).get("versions") or []}),
            entrypoints=sorted({closed(ENTRYPOINTS)(v) for v in (client.get(sid) or {}).get("entrypoints") or []})))

    for step, path in (("tasks", pl.JUDGED_TASKS), ("subagents", pl.JUDGED_SUB), ("questions", pl.QUESTIONS),
                       ("outputs", pl.OUTPUTS), ("lasting1", pl.LASTING1), ("lasting2", pl.LASTING2)):
        for x in pl.jl(path):
            tok = x.get("tokens") if isinstance(x.get("tokens"), dict) else {}
            n = len(x.get("tasks") or x.get("verdicts") or x.get("outputs") or [])
            tid = x.get("task_id") or (x.get("key") if step == "lasting2" else None)
            out = tid in gone   # a call about a task left out: what it cost, and nothing that names the task
            t["judge_calls"].append(dict(
                step=step, question=x.get("question"), task_id=None if out else tid,
                n=n or None, sources=None if out else sources(x=x),
                value=x.get("value") if step == "questions" and is_num(x.get("value")) and not out else None, model=model_name(x["model"]) if x.get("model") else None,
                effort=closed(EFFORTS)(x["effort"]) if x.get("effort") else None, cost_usd=x.get("cost"), chars=x.get("chars"),
                cache_read=x.get("cache_read"), cache_write=x.get("cache_write"),
                tokens={k: v for k, v in tok.items() if is_num(v)} or None,
                reason=None if out else x.get("reason"), superseded=None))
    steps = {"tasks": "tasks", "subagents": "subagents", "questions": "questions", "outputs": "outputs", "lasting1": "lasting1", "lasting2": "lasting2"}
    for x in pl.jl(pl.SUPERSEDED):   # calls whose answers are out of use: what they cost, and nothing that names a task
        tok = x.get("tokens") if isinstance(x.get("tokens"), dict) else {}
        t["judge_calls"].append(dict(
            step=steps.get(x.get("step")), question=x.get("question") if x.get("question") in QUESTIONS_SHARED else None,
            value=None, task_id=None, n=None, sources=None, model=model_name(x["model"]) if x.get("model") else None,
            effort=closed(EFFORTS)(x["effort"]) if x.get("effort") else None, cost_usd=x.get("cost"), chars=x.get("chars"),
            cache_read=x.get("cache_read"), cache_write=x.get("cache_write"), tokens={k: v for k, v in tok.items() if is_num(v)} or None,
            reason=None, superseded=True))

    meta_path = os.path.join(pl.W, "meta.json")
    meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
    raw_tools = {k for e in eps for k in e.get("tool_counts") or {}} | {k for a in agents for k in a.get("tool_counts") or {}}
    raw_models = ({m for x in eps + agents for m in (x.get("detail") or {}).get("tokens") or {}}
                  | {m for a in agents for m in a.get("models") or {}} | {r["model"] for r in rows if r.get("model")})
    for name in t:   # every row says which export it is from
        t[name] = [dict(run_id=run_id, **row) for row in t[name]]
    manifest = dict(
        share_schema=9, tables={name: len(v) for name, v in t.items()},   # 8: refusals (2026-12-03); 9: participant_code in the summary, when given (2026-12-16)
        utc_offset_minutes=-(time.altzone if time.localtime().tm_isdst > 0 else time.timezone) // 60,
        platform=closed(PLATFORMS)(sys.platform), python=".".join(map(str, sys.version_info[:3])), extracted_at=meta.get("extracted_at"),
        skill_commit=skill_commit(cc.HERE),
        code_sha256={f: sha(os.path.join(cc.HERE, f)) for f in ("ccusage.py", "pipeline.py", "skill_run.py", "share_bundle.py",
                                                                 "codex_adapter.py", "taxonomy_onet_ext.md")
                     if os.path.exists(os.path.join(cc.HERE, f))},
        prompts_sha256={os.path.relpath(os.path.join(d, f), pl.JUDGES).replace(os.sep, "/"): sha(os.path.join(d, f))
                        for d, _, fs in os.walk(pl.JUDGES) if os.path.basename(d) != "merge" for f in fs if f.endswith(".md")},
        has_detail=any(e.get("detail") for e in eps), has_span_split=all("main_spans" in e for e in eps),
        tools_other_names=sum(1 for k in raw_tools if tool_name(k) == "other"),
        mcp_other_servers=len({str(k).split("__")[1] for k in raw_tools if tool_name(k) == "mcp_other" and str(k).count("__") >= 2}),
        mcp_tools_unnamed=sum(1 for k in raw_tools if tool_name(k).endswith("__other")),
        models_other=sum(1 for m in raw_models if model_name(m) == "other"),
        bash_other_names=len({k for e in eps for k in (e.get("detail") or {}).get("bash") or {} if bash_name(k) == "other"}),
        sessions=meta.get("sessions"), kit_sessions_excluded=meta.get("kit_sessions_excluded"),
        sessions_without_person_prompt=meta.get("sessions_without_person_prompt"), legacy_episodes=meta.get("legacy_episodes"),
        turns_by_initiator=meta.get("episodes_by_initiator"), runs_by_kind=meta.get("agents_by_kind"),
        runs_by_parent=meta.get("agents_by_parent"), runs_max_depth=meta.get("agents_max_depth"),
        codex_exec_launches=meta.get("codex_exec_launches"), codex_exec_unlogged=meta.get("codex_exec_unlogged"),
        client_versions=sorted({version_name(v) for v in meta.get("cc_versions") or []}),
        human_time_by_model=dict(collections.Counter(model_name(m) for ms in pl.human_time_estimates().values() for m in ms)),
        # what the judges have no answer for: turns in no task (left out of every table here) and questions with no value,
        # by reason: the judge model declined on content grounds (refusal) or every attempt failed (error)
        not_judged=dict(collections.Counter(f"turns_{why}" for why in pl.not_judged_turns().values())
                        + collections.Counter(f"questions_{x.get('not_judged') or 'error'}" for x in
                                              {x["key"]: x for x in pl.jl(pl.QUESTIONS)}.values() if x.get("failed") and x["task_id"] not in gone)),
        constants=dict(human_cap_min=pl.HUMAN_CAP_MIN, human_floor_min=pl.HUMAN_FLOOR_MIN, idle_gap_s=cc.WORK_GAP_S,
                       long_shell_s=cc.LONG_SHELL_S, horizon_days=pl.HORIZON_DAYS, task_judge_version=pl.TASK_JUDGE_VERSION))
    return t, manifest


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]


def skill_commit(here):
    """The commit of the skill that ran, 12 characters, or 'unknown': which version of the code made this export.
    For an installed plugin, the commit Claude Code recorded when it installed or last updated it; for a git checkout
    of the code (a developer's copy, or a clone used with Codex), the commit checked out. A folder inside some other
    repository is not a checkout of the skill, so git is asked only when the folder is the repository's top."""
    here = os.path.realpath(here)
    try:
        base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        installed = json.load(open(os.path.join(base, "plugins", "installed_plugins.json"))).get("plugins") or {}
        for entries in installed.values():
            for e in entries if isinstance(entries, list) else [entries]:
                c = str(e.get("gitCommitSha") or "")
                if os.path.realpath(e.get("installPath") or "") == here and re.fullmatch(r"[0-9a-f]{12,40}", c):
                    return c[:12]
    except (OSError, ValueError, AttributeError):
        pass
    try:
        git = lambda *a: subprocess.run(["git", "-C", here, *a], capture_output=True, text=True, timeout=10).stdout.strip()   # noqa: E731
        if os.path.realpath(git("rev-parse", "--show-toplevel") or "/nonexistent") == here:
            c = git("rev-parse", "HEAD")
            if re.fullmatch(r"[0-9a-f]{40}", c):
                return c[:12]
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def problems(tables, manifest):
    """Every place a value breaks its rule, as `table.field` paths (no values)."""
    bad = []
    for name, rows in tables.items():
        rule = OBJ(**{f: r for f, r, _ in TABLES[name][1]})
        for n, row in enumerate(rows):
            bad += [f"{name}[{n}]{p}" for p in check(rule, row)]
    return bad + ["manifest" + p for p in check(MANIFEST, manifest)]


def write(tables, share_dir):
    for name, rows in tables.items():
        with open(os.path.join(share_dir, f"{name}_share.jsonl"), "w") as fh:
            for row in rows:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def readme():
    """What each table holds, field by field, for share/README.txt and the participant's summary."""
    out = []
    for name, (what, fields) in TABLES.items():
        out.append(f"{name}_share.jsonl: {what}")
        out += [f"  {f}: {h}" for f, _, h in fields]
        out.append("")
    return out + [TOOL_NOTE]
