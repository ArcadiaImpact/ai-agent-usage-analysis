#!/usr/bin/env python3
"""ccusage — measure how much research work you hand off to Claude Code.

Reads your local Claude Code transcripts (~/.claude/projects), computes logged
metrics, has a pinned Claude judge segment the sessions into tasks and label
them, and writes result.json: aggregate numbers only, no prompts, paths or code.

    python3 ccusage.py run                 # extract + judge + aggregate
    python3 ccusage.py validate            # optional: blind yes/no sheet for volunteers
    python3 ccusage.py validate --answers answers.json

Standard library only. The judge calls headless Claude Code (`claude -p`) on
your own plan, with no session persistence, so it leaves no transcripts.
"""
import argparse, bisect, collections, concurrent.futures as cf, datetime as dt, glob, hashlib, itertools
import functools, json, os, random, re, shlex, shutil, subprocess, sys

KIT_VERSION = "1.7.0-dev"
SCHEMA_VERSION = 5
SENTINEL = "CCUSAGE-KIT-RUN"          # sessions containing this in a prompt are the kit's own; excluded
ALS = [1, 2, 3, 4, 5]
SUCCESS = ["yes", "partial", "no", "unclear"]
BUCKETS = ["<1h", "1-4h", "4-8h", "1-3d", ">3d"]
PHASES = ["Decide", "Design", "Build", "Run", "Analyze", "Communicate"]
# $/MTok (input, output) per model-name substring: see study_config.json; cache write 1.25x (5m) / 2x (1h), read 0.1x input.

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.environ.get("CCUSAGE_WORK") or os.path.join(HERE, "work")   # the skill (skill_run.py) and the tests set it


def load_config(path=os.path.join(HERE, "study_config.json")):
    """study_config.json holds everything that must be identical across respondents. Unknown keys are errors."""
    cfg = json.load(open(path))
    allowed = {"study_id": None, "window": {"days", "until"},
               "judge": {"model", "openai_model", "openrouter_model", "openrouter_provider", "effort", "episodes_per_call", "parallel_calls", "attempts_per_call", "max_attempts_total",
                         "timeout_seconds", "human_time_models"},
               "timing": {"idle_gap_minutes", "hours_per_workday"},
               "validation": {"n_tasks", "min_prompts_per_task", "seed"}, "prices_usd_per_mtok": None,
               "speed_price_multipliers": None}
    for k, v in cfg.items():
        if k not in allowed:
            raise ValueError(f"study_config.json: unknown key {k!r}")
        if allowed[k] is not None and set(v) - allowed[k]:
            raise ValueError(f"study_config.json: unknown key(s) under {k!r}: {sorted(set(v) - allowed[k])}")
    return cfg


CFG = load_config()
if os.environ.get("CCUSAGE_PARALLEL_CALLS"):   # a machine short of memory can run fewer judge calls at once (each is its own
    CFG["judge"]["parallel_calls"] = max(1, int(os.environ["CCUSAGE_PARALLEL_CALLS"]))   # `claude -p` process); answers do not depend on it
STUDY_ID = CFG["study_id"]
JUDGE_MODEL = CFG["judge"]["model"]
JUDGE_EFFORT = CFG["judge"]["effort"]
CHUNK = CFG["judge"]["episodes_per_call"]
WORK_GAP_S = 60 * CFG["timing"]["idle_gap_minutes"]
HOURS_PER_WORKDAY = CFG["timing"]["hours_per_workday"]
PRICES = [tuple(x) for x in CFG["prices_usd_per_mtok"]]
SPEED_MULT = CFG.get("speed_price_multipliers") or {}


def speed_multiplier(m, speed):
    """What a reply at this speed costs as a multiple of the standard price (2026-12-13). speed is the reply's
    usage.speed: Claude Code's own field ("fast" = fast mode), and for Codex the thread's service tier as
    codex_adapter.py writes it ("fast" = Fast mode, "ultrafast"). study_config.json holds, per speed, a default and
    the models that differ (first name found in the model name wins). Any other speed, or none, is the standard price.
    Codex records the tier that was asked for, not the one served, so a request that was downgraded is over-priced."""
    table = SPEED_MULT.get(speed) if isinstance(speed, str) else None
    if not table:
        return 1
    return next((v for k, v in table.items() if k != "default" and k in m), table.get("default", 1))


def P(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


SNAPSHOT = {}  # path -> byte size at extraction; reads never go past it (live sessions keep appending)


def _pieces(raw):
    """One line of a file as read_lines always gave it: str.splitlines also breaks at a few rare characters."""
    return raw.decode("utf-8", errors="replace").splitlines() or [""]


def iter_lines(path):
    """A file's lines, one at a time, no further than the snapshot (a line still being written is not part of it).
    The whole file is never held at once: a 94 MB transcript took several times that as bytes, text and a list of
    lines (2026-11-27)."""
    limit = SNAPSHOT.get(path)
    left = limit
    with open(path, "rb") as fh:
        for raw in fh:
            if limit is not None:
                raw = raw[:left]
                left -= len(raw)
                if not raw.endswith(b"\n"):
                    return
            yield from _pieces(raw)


def read_lines(path):
    return list(iter_lines(path))


def last_lines(path, n):
    """The last n lines of read_lines(path), reading only the end of the file."""
    limit = SNAPSHOT.get(path)
    with open(path, "rb") as fh:
        end = fh.seek(0, 2) if limit is None else min(limit, fh.seek(0, 2))
        size = 1 << 16
        while True:
            start = max(0, end - size)
            fh.seek(start)
            data = fh.read(end - start)
            if start == 0 or data.count(b"\n") > n + 1:
                break
            size *= 4
    if limit is not None and not data.endswith(b"\n"):
        data = data[:data.rfind(b"\n") + 1]
    if start:
        data = data[data.find(b"\n") + 1:]   # the first line of the piece may be cut
    return data.decode("utf-8", errors="replace").splitlines()[-n:]


def jl(path):
    out = []
    if True:
        for line in iter_lines(path):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def tail(s, n):
    """The last n characters of s, marked when its beginning was cut."""
    s = (s or "").strip()
    return s if len(s) <= n else "[…] " + s[-n:]


def clip(s, head, tail=0):
    s = (s or "").strip()
    if len(s) <= head + tail:
        return s
    return s[:head] + " …[clipped]… " + (s[-tail:] if tail else "")


# the note an editor extension puts in front of a message: the file open or the text selected when it was sent
IDE_NOTE = re.compile(r"\s*<(ide_opened_file|ide_selection)>.*?</\1>", re.S)


def own_words(txt):
    """txt without the editor notes at its start (2026-12-14). The VS Code extension puts <ide_opened_file> or
    <ide_selection> in front of what the person typed, in the same message; the message then started with "<" and
    was not counted as theirs (about 4% of one researcher's typed messages)."""
    while True:
        m = IDE_NOTE.match(txt)
        if not m:
            return txt
        txt = txt[m.end():]


def is_human(rec, txt):
    """A prompt the person typed (not a tool result, compaction summary, slash command, notification). Editor notes in
    front of it are skipped (own_words); a message that is only an editor note is not one."""
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isCompactSummary"):
        return False
    txt = own_words(txt)
    o = rec.get("origin")
    if isinstance(o, dict):
        return o.get("kind") == "human" and bool(txt.strip()) and not txt.lstrip().startswith("<")
    t = txt.lstrip()  # older Claude Code versions have no origin field
    return bool(t) and not t.startswith(("<", "[Request interrupted", "This session is being continued"))


# Who started a turn. Claude Code marks the message that starts a turn with turnOrigin: human, sdk (a script), scheduled,
# peer (another agent), or task_notification / system / host_synthetic (which continue a turn rather than start one).
# Older versions have no turnOrigin; there is_human decides, as before. CCUSAGE_LEGACY_EPISODES=1 restores the rule the
# team snapshot was built with: only is_human starts a turn (sdk prompts count as typed, other sessions are dropped).
LEGACY = os.environ.get("CCUSAGE_LEGACY_EPISODES") == "1"
INITIATORS = ("person", "script", "schedule", "agent")


def turn_initiator(rec, txt):
    """'person' | 'script' | 'schedule' | 'agent' if this record starts a turn, else None."""
    if LEGACY:
        return "person" if is_human(rec, txt) else None
    if rec.get("type") != "user" or rec.get("isCompactSummary") or not txt.strip():
        return None
    to, o = rec.get("turnOrigin"), rec.get("origin")
    kind = o.get("kind") if isinstance(o, dict) else None
    # who started it is checked before isMeta: a scheduled prompt or a message from another agent is marked isMeta (not
    # typed by the person) but still starts a turn (until 2026-11-26 the isMeta check came first, so none did)
    if to == "sdk":
        return "script"
    if to == "scheduled":
        return "schedule"
    if to == "peer":
        return "agent"
    if rec.get("isMeta"):
        return None
    if kind == "peer":
        return "agent"
    if to in ("task_notification", "system", "host_synthetic"):
        return None
    return "person" if is_human(rec, txt) else None


def tool_result_texts(records):
    """[(time of the tool call, result text)] for every tool result in these records."""
    started, out = {}, []
    for r in records:
        ts, c = r.get("timestamp"), (r.get("message") or {}).get("content")
        if not ts or not isinstance(c, list):
            continue
        for b in c:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                started[b.get("id")] = P(ts)
            elif b.get("type") == "tool_result":
                x = b.get("content")
                out.append((started.get(b.get("tool_use_id"), P(ts)), x if isinstance(x, str) else json.dumps(x or "")))
    return out


def agent_launches(records):
    """{sub-agent id: launch time} from the launch results in these records. Claude Code puts the launched agent's id in
    the result's toolUseResult (agentId; agent_id or teammate_id for agent teams); the launch time is the launch call's.
    Not every result carries that field (launches from inside a sub-agent do not); agent_records() then searches the
    result text for the id."""
    started, out = {}, {}
    for r in records:
        ts, c = r.get("timestamp"), (r.get("message") or {}).get("content")
        if not ts or not isinstance(c, list):
            continue
        if r.get("type") == "assistant":
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    started[b.get("id")] = P(ts)
        elif isinstance(r.get("toolUseResult"), dict):
            tu = r["toolUseResult"]
            aid = tu.get("agentId") or tu.get("agent_id") or tu.get("teammate_id")
            if aid:
                tid = next((b.get("tool_use_id") for b in c if isinstance(b, dict) and b.get("type") == "tool_result"), None)
                out.setdefault(str(aid), started.get(tid, P(ts)))
    return out


def merged_spans(ts, gap=WORK_GAP_S):
    spans = []
    for t in sorted(ts):
        if spans and (t - spans[-1][1]).total_seconds() <= gap:
            spans[-1][1] = t
        else:
            spans.append([t, t])
    return spans


HUMAN_WAIT_TOOLS = {"AskUserQuestion", "ExitPlanMode"}  # the call stays open until the person answers
LONG_SHELL_S = 300                                     # a shell call longer than this is waiting on a job
BUCKETS_T = ("working", "waiting_jobs", "waiting_you", "idle")


RUNTIME_GAP_S = 30 * 60   # OpenAI's agent runtime: a gap of more than 30 minutes between events in a turn is inactive


def runtime_s(a, b, marks):
    """Seconds of [a, b] by OpenAI's rule for agent runtime (references/openai-comparison.md, Agent workdays): the time
    between consecutive records, leaving out every gap longer than 30 minutes. Unlike the working / waiting split
    below, it counts short waits of any kind and drops a long silent wait even when a tool call is open."""
    pts = sorted({a, b, *(t for t, _ in marks if a <= t <= b)})
    return sum(d for d in ((q - p).total_seconds() for p, q in zip(pts, pts[1:])) if d <= RUNTIME_GAP_S)


def classify_window(a, b, marks, tools):
    """Split [a, b] into seconds of working / waiting_jobs / waiting_you / idle.

    marks: [(ts, kind)] for records in the window, kind in assistant|notification|human|other.
    tools: [(start, end, name)] tool calls (tool_use -> tool_result).
    Each segment between consecutive timestamps gets exactly one bucket, first matching rule wins:
      1 a question/approval tool is open across it        -> waiting_you
      2 a shell call longer than LONG_SHELL_S is open      -> waiting_jobs
      3 any other tool call is open                        -> working
      4 it ends with Claude output and is <= idle gap      -> working   (generation)
      5 it ends with a background-task notification        -> waiting_jobs
      6 it ends with a prompt from the person              -> waiting_you
      7 otherwise, <= idle gap                             -> working   (short processing gap)
      8 otherwise                                          -> idle
    """
    out = dict.fromkeys(BUCKETS_T, 0.0)
    at = {}
    for t, kind in marks:
        if a <= t <= b:
            at.setdefault(t, set()).add(kind)
    pts = sorted({a, b, *at})
    spans = []
    for p_, q in zip(pts, pts[1:]):
        seg = (q - p_).total_seconds()
        if seg <= 0:
            continue
        open_ = [(s_, e_, n) for s_, e_, n in tools if s_ <= p_ and e_ >= q]
        kinds = at.get(q, set())
        if any(n in HUMAN_WAIT_TOOLS for _, _, n in open_):
            k = "waiting_you"
        elif any(n == "Bash" and (e_ - s_).total_seconds() > LONG_SHELL_S for s_, e_, n in open_):
            k = "waiting_jobs"
        elif open_:
            k = "working"
        elif "assistant" in kinds and seg <= WORK_GAP_S:
            k = "working"
        elif "notification" in kinds:
            k = "waiting_jobs"
        elif "human" in kinds:
            k = "waiting_you"
        elif seg <= WORK_GAP_S:
            k = "working"
        else:
            k = "idle"
        out[k] += seg
        if k in ("working", "waiting_jobs"):
            spans.append([p_, q])
    merged = []
    for x, y in spans:
        if merged and x <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], y)
        else:
            merged.append([x, y])
    return out, merged


def marks_and_tools(recs):
    """Timestamped record kinds and tool-call intervals for classify_window."""
    marks, starts, tools = [], {}, []
    for r in recs:
        ts = r.get("timestamp")
        if not ts or r.get("type") not in ("user", "assistant"):
            continue
        t = P(ts)
        c = (r.get("message") or {}).get("content")
        txt = text_of(c)
        o = r.get("origin") if isinstance(r.get("origin"), dict) else {}
        kind = ("assistant" if r["type"] == "assistant" else "notification" if o.get("kind") == "task-notification"
                else "human" if is_human(r, txt) else "other")
        marks.append((t, kind))
        for blk in c if isinstance(c, list) else []:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "tool_use":
                starts[blk.get("id")] = (t, blk.get("name"))
            elif blk.get("type") == "tool_result" and blk.get("tool_use_id") in starts:
                s_, n = starts.pop(blk["tool_use_id"])
                tools.append((s_, t, n))
    return marks, tools


def price(model, u):
    m = (model or "").lower()
    if m.startswith("anthropic/"):   # OpenRouter's name (anthropic/claude-opus-5.5) -> claude-opus-5-5, as the price list writes it
        m = re.sub(r"(\d)\.(\d)", r"\1-\2", m.split("/", 1)[1])
    for key, pin, pout, *rest in PRICES:
        if key in m:
            cc = u.get("cache_creation") or {}
            w1h = cc.get("ephemeral_1h_input_tokens", 0) or 0
            w5m = (u.get("cache_creation_input_tokens", 0) or 0) - w1h
            fresh = u.get("input_tokens", 0) or 0
            read = u.get("cache_read_input_tokens", 0) or 0
            # optional 4th field: cache-read price as a multiple of the input price (published default 0.1; 0.05 on
            # Opus 5.5 / Sonnet 5.5, 0.025 on Fable 5.1 / 5.2). Optional 5th: [prompt tokens, $ input, $ output] above
            # which a higher rate applies (Haiku 5.5). Cache writes are 1.25x (5 minutes) and 2x (1 hour) on every model.
            rmult = rest[0] if rest else 0.1
            if len(rest) > 1 and fresh + w5m + w1h + read > rest[1][0]:
                pin, pout = rest[1][1], rest[1][2]
            # a fast-mode reply costs a multiple of all of these, cache prices included (speed_multiplier)
            return speed_multiplier(m, u.get("speed")) * (pin * (fresh + 1.25 * w5m + 2 * w1h + rmult * read)
                                                          + pout * (u.get("output_tokens", 0) or 0)) / 1e6
    return None


# ---------------------------------------------------------------- per-turn detail: counts and fixed labels, no text

TOKEN_FIELDS = ("calls", "inp", "cache_read", "cache_w5m", "cache_w1h", "out", "thinking", "ctx_max")
DETAIL_COUNTS = ("effort", "speed", "stop", "permission", "safety", "safety_reasons", "bash")
# A denial is the whole tool result and starts with Claude Code's own sentence; text that merely quotes it (a log being
# read, a search result) does not count. The classifier's category follows shortly after, e.g. Reason: [Git Destructive].
SAFETY_DENIED = re.compile(r"Permission for this \w+ was denied by (the Claude Code auto mode classifier|a built-in Claude Code safety check)")
SAFETY_REASON = re.compile(r"Reason: \[([A-Za-z][A-Za-z ,/&\-]{0,58})\]")
BASH_SKIP = {"sudo", "nohup", "time", "env", "exec", "command"}
BASH_SETUP = {"cd", "export", "source", "set", "."}


def _vocab(s):
    """A value from the coding agent's own vocabulary (an effort level, a stop reason), or "other" if it looks like text."""
    s = str(s)
    return s if re.fullmatch(r"[A-Za-z0-9_.\-]{1,40}", s) else "other"


def bash_head(cmd):
    """The program a shell command starts with (git, python, ...), after VAR=value prefixes and sudo-like wrappers. A
    command that opens with cd, export, source or set (`cd repo && pytest`) is named by what follows."""
    head = ""
    for part in re.split(r"&&|;|\n", str(cmd))[:4]:
        wrapped = False
        for tok in part.split()[:8]:
            if tok in BASH_SKIP or ("=" in tok and not tok.startswith(("/", ".", "-"))):
                continue
            if tok == "timeout" or (wrapped and re.fullmatch(r"-\S*|\d+(\.\d+)?[smhd]?", tok)):   # `timeout 600 python ...`
                wrapped = True
                continue
            head = os.path.basename(tok)[:30]
            break
        if head and head not in BASH_SETUP:
            break
    return head


def new_detail():
    return dict(tokens={}, web_search=0, web_fetch=0, compactions=0, **{k: {} for k in DETAIL_COUNTS})


def add_detail(a, b):
    """Add detail b into detail a (in place)."""
    for model, row in b["tokens"].items():
        t = a["tokens"].setdefault(model, dict.fromkeys(TOKEN_FIELDS, 0))
        for k in TOKEN_FIELDS:
            t[k] = max(t[k], row[k]) if k == "ctx_max" else t[k] + row[k]
    for k in ("web_search", "web_fetch", "compactions"):
        a[k] += b[k]
    for k in DETAIL_COUNTS:
        for name, n in b[k].items():
            a[k][name] = a[k].get(name, 0) + n
    return a


def detail_of(records, seen=None):
    """What a stretch of log records holds beyond time and output tokens, as counts: tokens by type per model (each
    reply once; a streamed reply repeats its usage, so the largest output count is kept), reasoning effort, speed and
    stop reason per reply, permission decisions, safety filters and permission guards that fired (the signatures the
    November friction analysis used), compactions, and the programs shell commands started with.
    seen: reply id -> where it was counted, shared across the calls for one transcript."""
    seen = {} if seen is None else seen
    d = new_detail()

    def count(group, name):
        d[group][name] = d[group].get(name, 0) + 1
    for r in records:
        t = r.get("type")
        m = r.get("message") if isinstance(r.get("message"), dict) else {}
        c = m.get("content")
        blocks = [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []
        pd = r.get("permissionDecision")
        if isinstance(pd, dict):
            count("permission", ":".join(_vocab(pd.get(k) or "none") for k in ("decision", "source", "reasonType")))
        if t == "system":
            d["compactions"] += r.get("subtype") == "compact_boundary"
            if "safeguards stopped the response above" in str(r.get("content")):
                count("safety", "model_stop")
        elif t == "user":
            for b in blocks:
                if b.get("type") == "tool_result" and b.get("is_error"):
                    tx = text_of(b.get("content")).lstrip()[:400]
                    hit = SAFETY_DENIED.match(tx)
                    if hit and "auto mode" in hit.group(1):
                        count("safety", "auto_mode")
                        why = SAFETY_REASON.search(tx)
                        count("safety_reasons", re.sub(r"[^A-Za-z]+", "_", why.group(1)).strip("_")[:40] if why else "unlabelled")
                    elif hit:
                        count("safety", "builtin")
        elif t == "assistant":
            if r.get("isApiErrorMessage") and "safeguards flagged this message" in text_of(c):
                count("safety", "model_hard")
            for b in blocks:
                if b.get("type") == "tool_use" and b.get("name") == "Bash":
                    count("bash", bash_head((b.get("input") or {}).get("command") or ""))
            if not real_model(m.get("model")):
                continue
            u = m.get("usage") or {}
            if not u:   # not a reply of its own: the Codex adapter writes a reply's text and tool calls as separate records
                continue    # and its usage as one more, so only the record with usage is counted
            out = u.get("output_tokens", 0) or 0
            mid = m.get("id") or r.get("requestId")
            if mid is not None and mid in seen:
                row, prev = seen[mid]
                if out > prev:
                    row["out"] += out - prev
                    seen[mid] = (row, out)
                continue
            cc = u.get("cache_creation") or {}
            w1h = cc.get("ephemeral_1h_input_tokens", 0) or 0
            w5m = max((u.get("cache_creation_input_tokens", 0) or 0) - w1h, 0)
            fresh, read = u.get("input_tokens", 0) or 0, u.get("cache_read_input_tokens", 0) or 0
            row = d["tokens"].setdefault(m["model"], dict.fromkeys(TOKEN_FIELDS, 0))
            for k, v in (("calls", 1), ("inp", fresh), ("cache_read", read), ("cache_w5m", w5m), ("cache_w1h", w1h), ("out", out),
                         ("thinking", (u.get("output_tokens_details") or {}).get("thinking_tokens", 0) or 0)):
                row[k] += v
            row["ctx_max"] = max(row["ctx_max"], fresh + read + w5m + w1h)
            if mid is not None:
                seen[mid] = (row, out)
            stu = u.get("server_tool_use") or {}
            d["web_search"] += stu.get("web_search_requests", 0) or 0
            d["web_fetch"] += stu.get("web_fetch_requests", 0) or 0
            count("effort", _vocab(r.get("effort") or "none"))
            count("speed", _vocab(u.get("speed") or "none"))
            count("stop", _vocab(m.get("stop_reason") or "none"))
    return d


# ---------------------------------------------------------------- extract

_CODEX_ROOT = None
_SLACK_ROOT = None


def roots():
    """Where transcripts are read from: Claude Code's projects folder, plus (opt-in) Codex logs. Set CCUSAGE_CODEX_DIR to
    a Codex sessions tree, or several joined with ':' (codex_adapter.log_dirs), and codex_adapter.py rewrites it as Claude Code-shaped transcripts under
    work/codex_projects, which is then read exactly like the projects folder. Likewise CCUSAGE_SLACK_DIR: a Claude Tag
    (Claude in Slack) thread export, rewritten by slack_adapter.py under work/slack_projects (conversation only: no tool
    calls; CCUSAGE_SLACK_ME is the person's Slack user id, needed for threads they did not start)."""
    global _CODEX_ROOT, _SLACK_ROOT
    if os.environ.get("CCUSAGE_TAG_DIR"):   # Claude Tag mode (skill_run.py --source tag): only the converted sessions
        return [os.environ["CCUSAGE_TAG_DIR"]]
    base = os.path.abspath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))   # a relative path missed transcripts (2026-11-26)
    out = [os.path.join(base, "projects")]
    src = os.environ.get("CCUSAGE_CODEX_DIR")
    if src:
        if _CODEX_ROOT is None:
            import codex_adapter
            src = os.pathsep.join(os.path.abspath(os.path.expanduser(d)) for d in codex_adapter.split_dirs(src))
            _CODEX_ROOT = os.path.join(WORK, "codex_projects")
            if LEGACY:   # the snapshot's rule: exec runs and guardian reviews left out
                stats = codex_adapter.convert(src, _CODEX_ROOT, os.environ.get("CCUSAGE_CODEX_EXEC", "skip"))
            else:
                # guardian threads (Codex's automatic approval reviewer) are left out: no work of their own (decided 2026-11-19)
                stats = codex_adapter.convert(src, _CODEX_ROOT, "skip", guardian="skip")
                stats.update(link_codex_exec(codex_adapter, src, out[0], _CODEX_ROOT))
            print(f"codex: {stats}")
        out.append(_CODEX_ROOT)
    src = os.environ.get("CCUSAGE_SLACK_DIR")
    if src:
        if _SLACK_ROOT is None:
            import slack_adapter
            _SLACK_ROOT = os.path.join(WORK, "slack_projects")
            print(f"slack: {slack_adapter.convert(os.path.abspath(os.path.expanduser(src)), _SLACK_ROOT, os.environ.get('CCUSAGE_SLACK_ME'))}")
        out.append(_SLACK_ROOT)
    return out


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
REDIRECT = re.compile(r"(?:>>?|\btee(?:\s+-a)?)\s*(['\"]?)([^\s'\";&|<>]+)\1")
CODEX_ARGV = re.compile(r"""codex\\?['"]\s*,\s*\\?['"](?:exec|e)\\?['"]""")   # ["codex", "exec", ...] in a Python script, also JSON-escaped
SHELL_PREFIX = {"nohup", "env", "time", "setsid", "exec", "sudo", "command", "caffeinate", "nice", "stdbuf", "timeout",
                "gtimeout", "unbuffer", "do", "then", "else", "if", "while", "until", "!", "{", "(", "builtin"}
SHELL_RUNNER = {"xargs", "parallel", "tmux", "screen", "watch"}
SCRIPT_RUNNER = {"bash", "sh", "zsh", "source", ".", "dash"}
NOT_RUNNING = {"chmod", "chown", "cat", "ls", "echo", "printf", "grep", "rg", "sed", "awk", "head", "tail", "less", "wc",
               "cp", "mv", "rm", "ln", "touch", "git", "diff", "stat", "file", "vi", "vim", "nano", "code", "open", "test",
               "[", "[[", "shellcheck", "tee", "sort", "readlink", "realpath", "dirname", "basename", "md5sum", "sha256sum"}
CODEX_SCRIPTS = None   # names of scripts the Claude Code logs show being written with `codex exec` in them


def _split_heredocs(cmd):
    """A Bash command without its heredoc bodies, and the (target file, body) of each heredoc."""
    out, docs, ls, i = [], [], cmd.split("\n"), 0
    while i < len(ls):
        out.append(ls[i])
        m = HEREDOC.search(ls[i])
        if m:
            body, i = [], i + 1
            while i < len(ls) and ls[i].strip() != m.group(2):
                body.append(ls[i]); i += 1
            t = REDIRECT.search(ls[i - len(body) - 1])
            docs.append((t.group(2) if t else None, "\n".join(body)))
        i += 1
    return "\n".join(out), docs


def _segments(cmd):
    """Simple commands of a Bash command line, as token lists (heredoc bodies and comments dropped)."""
    lines_ = [re.sub(r"(^|\s)#.*$", "", l) for l in _split_heredocs(cmd)[0].split("\n")]   # comments, line by line
    text = " ; ".join(lines_)
    try:
        lx = shlex.shlex(text, posix=True, punctuation_chars=True)
        lx.whitespace_split, lx.commenters = True, ""
        toks = list(lx)
    except ValueError:
        toks = text.split()
    seg = []
    for t in toks:
        if t in (";", "&&", "||", "|", "&", ";;", "(", ")", "()", "|&"):
            if seg:
                yield seg
            seg = []
        else:
            seg.append(t)
    if seg:
        yield seg


def codex_scripts():
    """Scripts that run `codex exec`: written in the Claude Code logs by the Write or Edit tool or by a Bash heredoc or
    redirect whose text holds `codex exec` (a wrapper such as run_codex.sh for parallel builders). Matched by file
    name. Found once per run, across all sessions: a script written in one session is often run from another."""
    global CODEX_SCRIPTS
    if CODEX_SCRIPTS is not None:
        return CODEX_SCRIPTS
    CODEX_SCRIPTS = set()
    base = os.path.join(os.path.abspath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")), "projects")
    for f in glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True):
        with open(f, errors="replace") as fh:
            for line in fh:
                if "codex exec" not in line and not CODEX_ARGV.search(line):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                c = (r.get("message") or {}).get("content") if isinstance(r, dict) else None
                for b in c if isinstance(c, list) else []:
                    if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                        continue
                    inp = b.get("input") or {}
                    if b.get("name") in ("Write", "Edit", "MultiEdit"):
                        body = "\n".join(str(inp.get(k) or "") for k in ("content", "new_string")) + \
                            "\n".join(str(e.get("new_string") or "") for e in inp.get("edits") or [] if isinstance(e, dict))
                        if _script_launches(str(inp.get("file_path") or ""), body):
                            CODEX_SCRIPTS.add(os.path.basename(str(inp.get("file_path") or "")))
                    elif b.get("name") == "Bash":
                        cmd = str(inp.get("command") or "")
                        main, docs = _split_heredocs(cmd)
                        CODEX_SCRIPTS.update(os.path.basename(t) for t, body in docs if t and _script_launches(t, body))
                        for line_ in main.split("\n"):   # echo '... codex exec ...' > run.sh
                            if "codex exec" in line_ and re.match(r"^\s*(echo|printf|cat)\b", line_) \
                                    and not launches_codex(line_, scripts=()):
                                CODEX_SCRIPTS.update(os.path.basename(m.group(2)) for m in REDIRECT.finditer(line_))
    CODEX_SCRIPTS = {n for n in CODEX_SCRIPTS if n and n != "null" and os.path.splitext(n)[1] in ("", ".sh", ".bash", ".zsh", ".py")}
    return CODEX_SCRIPTS


def _script_launches(path, body):
    """Whether a script's text starts `codex exec`, not just names it (a monitor that greps for it, a prompt about it)."""
    if path.endswith(".py"):
        return bool(CODEX_ARGV.search(body)) or \
            ("codex exec" in body and bool(re.search(r"subprocess|os\.system|os\.popen", body)))
    return "codex exec" in body and launches_codex(body, scripts=())


@functools.lru_cache(maxsize=4096)
def _launches(cmd, scripts):
    for seg in _segments(cmd):
        if _seg_launches(seg, scripts):
            return True
    return False


def _seg_launches(seg, scripts, depth=0):
    i = 0
    while i < len(seg):   # leading VAR=value and wrappers such as nohup, timeout 600, env -i
        t = seg[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t.startswith("-") or t in SHELL_PREFIX \
                or (i and seg[i - 1] in ("timeout", "gtimeout") and re.match(r"^[0-9.]+[smhd]?$", t)) \
                or (i and seg[i - 1] == "-n" and re.match(r"^-?[0-9]+$", t)):
            i += 1
        else:
            break
    seg = seg[i:]
    if not seg:
        return False
    prog = os.path.basename(seg[0])
    if prog in ("npx", "bunx", "pnpx") and len(seg) > 1 and "codex" in seg[1]:
        seg, prog = seg[1:], "codex"
    if prog == "codex":
        return ("exec" in seg[1:] or "e" in seg[1:2]) and not {"--help", "-h", "--version", "-V"} & set(seg)
    if prog in SCRIPT_RUNNER:
        k = next((k for k, t in enumerate(seg[1:], 1) if re.match(r"^-[a-z]*c[a-z]*$", t)), None)   # -c, -ic, -lc
        if k is not None:
            return k + 1 < len(seg) and depth < 3 and _launches(seg[k + 1], scripts)
        if "-n" in seg[1:]:
            return False   # bash -n: a syntax check, runs nothing
        script = next((t for t in seg[1:] if not t.startswith("-")), "")
        return os.path.basename(script) in scripts
    rest = seg[1:]
    if prog not in ("echo", "printf") and any(os.path.basename(t) == "codex" and "exec" in rest[k + 1:] for k, t in enumerate(rest)) \
            and not {"--help", "-h", "--version"} & set(rest):
        return True   # a wrapper that runs its arguments: noapi.sh codex exec ..., xargs codex exec, parallel ...
    if prog in SHELL_RUNNER and depth < 3 and any(" " in t and _launches(t, scripts) for t in rest):
        return True
    # a launcher script, run directly or handed to another program that runs it (detach.sh final_a final.sh a)
    return prog in scripts or (prog not in NOT_RUNNING and any(os.path.basename(t) in scripts for t in rest))


def launches_codex(cmd, scripts=None):
    """Whether a Bash command starts a `codex exec` run, directly (also behind nohup, timeout, env, npx, bash -c, xargs)
    or through a script that runs it (codex_scripts). Until 2026-12-04 any command holding the words "codex exec" counted,
    which also took in `ps | grep "codex exec"` checks and heredocs that write wrapper scripts, and missed the wrapper
    scripts themselves (reported by Sid Baines)."""
    cmd = str(cmd or "")
    scripts = frozenset(codex_scripts() if scripts is None else scripts)
    if "codex" not in cmd and not any(sc in cmd for sc in scripts):
        return False
    return _launches(cmd, scripts)


EXTRA_SUBS = {}   # Claude Code session id -> `codex exec` runs it launched (and their spawned agents), as sub-agent files


def link_codex_exec(ca, codex_dir, cc_root, codex_root):
    """`codex exec` runs are headless Codex threads started by a script or by another agent. A run launched by a Claude
    Code agent becomes a sub-agent of that agent's session (work/codex_exec/<session>/), with the launching agent as its
    parent; the others become sessions of their own, started by a script (turnOrigin sdk). The logs hold no id linking
    the two tools, so the match is by time, as in analysis/maintainer/refresh/codex_exec_attach.py: a run belongs to the
    latest Bash call that launches `codex exec` (launches_codex: directly or through a wrapper script) that started before it, if it started before that call's result (+5 s) or
    within 120 s of the call (background launches return at once)."""
    exec_dir = os.path.join(WORK, "codex_exec")
    shutil.rmtree(exec_dir, ignore_errors=True)
    calls = []   # [start, end, session id, launching sub-agent id or None]
    scripts = codex_scripts()
    for f in glob.glob(os.path.join(cc_root, "**", "*.jsonl"), recursive=True):
        if os.path.basename(f).startswith("journal"):
            continue
        in_sub = os.sep + "subagents" + os.sep in f
        sid = f.split(os.sep + "subagents" + os.sep)[0].split(os.sep)[-1] if in_sub else os.path.basename(f)[:-6]
        pending = {}
        with open(f, errors="replace") as fh:
            for line in fh:
                if "codex" not in line and not (scripts and any(sc in line for sc in scripts)) \
                        and not (pending and "tool_result" in line):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                c = (r.get("message") or {}).get("content") if isinstance(r, dict) else None
                if not isinstance(c, list) or not r.get("timestamp"):
                    continue
                for b in c:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_use" and b.get("name") == "Bash" and \
                            launches_codex((b.get("input") or {}).get("command", "")):
                        pending[b.get("id")] = len(calls)
                        calls.append([P(r["timestamp"]), None, sid, str(r["agentId"]) if in_sub and r.get("agentId") else None])
                    elif b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                        calls[pending.pop(b["tool_use_id"])][1] = P(r["timestamp"])
    calls.sort(key=lambda x: x[0])
    starts = [c[0] for c in calls]
    metas = ca.scan(codex_dir)
    stats, used = collections.Counter(), set()

    def write(path, recs, **fields):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            for r in recs:
                fh.write(json.dumps(dict(r, **fields)) + "\n")
    for m in (m for m in metas if m["kind"] == "exec" and m.get("ts")):
        t = P(m["ts"])
        i = next((k for k in range(len(starts) - 1, -1, -1) if starts[k] <= t), None)
        hit = i is not None and ((calls[i][1] is not None and (t - calls[i][1]).total_seconds() <= 5)
                                 or (t - calls[i][0]).total_seconds() <= 120)
        kids = [x for x in metas if x["kind"] == "subagent" and x["root"] == m["id"] and not x["orphan"]]   # guardians left out
        if hit:
            _, _, sid, launcher = calls[i]
            used.add(i)
            base = os.path.join(exec_dir, sid)
            write(os.path.join(base, f"agent-{m['id']}.jsonl"), ca.convert_thread(m["path"], sid, human_prompts=False),
                  agentId=m["id"], codexKind="exec", execLauncher=launcher or "main")
            for x in kids:
                write(os.path.join(base, f"agent-{x['id']}.jsonl"), ca.convert_thread(x["path"], sid, human_prompts=False),
                      agentId=x["id"], codexParentThread=x["parent"], codexKind=x["kind"])
            EXTRA_SUBS.setdefault(sid, []).extend(os.path.join(base, f"agent-{y['id']}.jsonl") for y in [m] + kids)
            stats["exec_linked_to_claude_code"] += 1
        else:
            sid = ca.session_id(m["id"])
            d = os.path.join(codex_root, ca.slug(m["cwd"]))
            recs = ca.convert_thread(m["path"], sid)
            for r in recs:
                if r.get("type") == "user" and (r.get("origin") or {}).get("kind") == "human":
                    r["turnOrigin"] = "sdk"   # nobody typed it: a script (or an agent outside these logs) started it
            write(os.path.join(d, sid + ".jsonl"), recs)
            for x in kids:
                write(os.path.join(d, sid, "subagents", f"agent-{x['id']}.jsonl"), ca.convert_thread(x["path"], sid, human_prompts=False),
                      agentId=x["id"], codexParentThread=x["parent"], codexKind=x["kind"])
            stats["exec_own_session"] += 1
    stats["codex_exec_launch_calls"] = len(calls)
    stats["codex_exec_launch_calls_without_log"] = len(calls) - len(used)
    return dict(stats)


def subagent_files(main_path):
    """A session's subagent transcripts, in a fixed order: <session>/subagents/*.jsonl, plus the agents of
    workflow runs at <session>/subagents/workflows/<run>/agent-*.jsonl. A run's journal.jsonl is its event
    log (launched/started/result), not an agent, so it is not read."""
    base = main_path[:-6] + "/subagents"
    return sorted(glob.glob(base + "/*.jsonl")) + sorted(glob.glob(base + "/workflows/*/agent-*.jsonl")) \
        + sorted(EXTRA_SUBS.get(os.path.basename(main_path)[:-6], []))


def dedupe(records, seen):
    """Keep the first copy of each uuid; `seen` is shared across every file of one project directory.

    Desktop-app transcripts re-append a conversation's whole history after a `frame-link` record
    (resume, compaction), and a forked file replays its parent's history. The copies are identical in
    content and timestamp (only cwd/slug/promptId differ), so every copy after the first is noise:
    counted as-is they double prompts, tasks and gap-rule agent time. Records without a uuid pass."""
    out = []
    for r in records:
        u = r.get("uuid")
        if u is not None:
            if u in seen:
                continue
            seen.add(u)
        out.append(r)
    return out


def first_timestamp(path):
    for line in itertools.islice(iter_lines(path), 50):
        try:
            t = json.loads(line).get("timestamp")
        except ValueError:
            continue
        if t:
            return t
    return None


def last_timestamp(path):
    for line in reversed(last_lines(path, 50)):
        try:
            t = json.loads(line).get("timestamp")
        except ValueError:
            continue
        if t:
            return t
    return None


def main_files(root):
    """Every main transcript under `root`, across all project directories, in time order: 'first copy wins'
    needs a definite order, and a fork's file name says nothing about when it was forked. A fork, or a
    session resumed from another directory, opens with a replay of its parent's records, so first
    timestamps tie; the file that was active later sorts later, whichever directory it is in."""
    files = glob.glob(root + "/*/*.jsonl")
    return sorted(files, key=lambda f: (first_timestamp(f) or "~", last_timestamp(f) or "~", f))


CUTOFF = None  # set by extract(); records timestamped after it are ignored (snapshot of a live history)
PIN_CUTOFF = None  # set by `estimate --until`: the cutoff is the window's end, so a rerun reads the same records


def after_cutoff(r):
    return CUTOFF is not None and bool(r.get("timestamp")) and P(r["timestamp"]) > CUTOFF


def is_kit_dir(cwd, _cache={}):
    """True if `cwd` (a working directory recorded in a transcript) is this kit's folder. Resolving every recorded path is
    slow on machines whose file lookups are inspected by security software, and the paths may come from other machines;
    so only a path named like the kit folder is resolved, and each distinct path only once. A kit folder reached through
    a symlink with a different name is not recognised."""
    if cwd not in _cache:
        here = os.path.realpath(HERE)
        name = os.path.basename(os.path.normpath(cwd))
        _cache[cwd] = cwd == HERE or (name in (os.path.basename(HERE), os.path.basename(here))
                                      and os.path.realpath(cwd) == here)
    return _cache[cwd]


def after(ts):
    """An ISO timestamp one millisecond after ts (so a message placed after a record never ties with it)."""
    t = P(ts) + dt.timedelta(milliseconds=1)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def with_queued(records):
    """Records with Claude Code's queued messages added as user records (2026-11-26). A message sent while the agent is
    working is stored only as an `attachment` record of type `queued_command` (origin human, peer, task-notification,
    ...); until 2026-11-26 nothing read them, so the researcher's mid-turn messages (about 13% of their messages in the
    team's logs, Sept-Nov 2026) were missing. The researcher's own become ordinary user records (they start a turn, like
    a message sent while the agent is idle); the rest (other agents or sessions, task notifications, reminders) become
    isMeta user records, shown as text the researcher did not type. A queued message that was also written as a user
    record (rare) is not added twice. Attachments in ATTACHMENT_TEXT (files attached to a message, files changed outside the
    agent, editor selections) are added the same way, as text the person did not type."""
    if not any(r.get("type") == "attachment" for r in records):
        return records
    typed = {text_of((r.get("message") or {}).get("content")).strip()[:200] for r in records if r.get("type") == "user"}
    out, last, shown = [], "", {}
    for r in records:
        # a queued message is delivered where its record sits in the file; its timestamp is when it was typed, which can
        # be earlier than work the agent did before seeing it, so it is placed at the latest time seen so far (2026-11-26)
        own = r.get("timestamp") or ""
        at = own if own > last else (after(last) if last else own)
        if own:
            last = max(last, own)
        a = r.get("attachment") if r.get("type") == "attachment" else None
        if isinstance(a, dict) and a.get("type") in ATTACHMENT_TEXT and r.get("timestamp"):
            rec = attachment_record(dict(r, timestamp=at), a, shown)
            out += [r] + ([rec] if rec else [])
            if rec:
                last = max(last, at)
            continue
        if not (isinstance(a, dict) and a.get("type") == "queued_command" and r.get("timestamp")):
            out.append(r)
            continue
        prompt = a.get("prompt")
        txt = prompt if isinstance(prompt, str) else text_of(prompt)
        o = a.get("origin")
        kind = o.get("kind") if isinstance(o, dict) else o
        if not (txt or "").strip() or (kind == "human" and txt.strip()[:200] in typed):
            out.append(r)
            continue
        human = kind == "human" and not a.get("isMeta")
        out.append(r)
        last = max(last, at)
        out.append(dict(type="user", uuid=f"queued-{r.get('uuid') or a.get('delivery_id')}", timestamp=at,
                        sessionId=r.get("sessionId"), cwd=r.get("cwd"), queued=True,
                        origin=o if isinstance(o, dict) else {"kind": kind}, isMeta=not human,
                        message={"role": "user", "content": prompt if prompt is not None else txt}))
    return out


ATTACHMENT_HEAD, ATTACHMENT_TAIL = 3_000, 1_000   # attached text kept: beginning and end, the cut marked


def _where(a):
    return a.get("displayPath") or a.get("filename") or "?"


# Attachment records whose content reached the agent and can matter to a judge (tools/census.py, 2026-11-26): each
# becomes text the person did not type, with a header saying what it is. The rest are bookkeeping (see the census).
ATTACHMENT_TEXT = {
    "file": lambda a: (f"FILE CONTENT ADDED TO THE CONVERSATION ({_where(a)}; attached by the person, or re-added after a compaction):",
                       ((a.get("content") or {}).get("file") or {}).get("content")),
    "edited_text_file": lambda a: (f"A FILE CHANGED ON DISK ({_where(a)}; by the agent's commands or outside it), excerpt:", a.get("snippet")),
    "selected_lines_in_ide": lambda a: (f"LINES SELECTED IN THE EDITOR ({_where(a)}, lines {a.get('lineStart')}-{a.get('lineEnd')}):", a.get("content")),
    "opened_file_in_ide": lambda a: (f"FILE OPEN IN THE EDITOR: {_where(a)}", ""),
    "plan_file_reference": lambda a: (f"PLAN FILE REFERENCED: {_where(a)}", a.get("content") if isinstance(a.get("content"), str) else ""),
    "pdf_reference": lambda a: (f"PDF ATTACHED: {_where(a)}", ""),
}


def attachment_record(r, a, shown=None):
    """An isMeta user record holding an attachment's text (ATTACHMENT_TEXT), or None. shown: the files already added
    in this transcript; the same content again (Claude Code re-adds files after every compaction) becomes a short note."""
    head, body = ATTACHMENT_TEXT[a["type"]](a)
    body = body if isinstance(body, str) else ""
    if shown is not None and a["type"] == "file":
        key = (_where(a), hash(body))
        if key in shown:
            head, body = f"FILE CONTENT RE-ADDED ({_where(a)}; the same as shown earlier)", ""
        shown[key] = True
    body = clip(body, ATTACHMENT_HEAD, ATTACHMENT_TAIL)
    return dict(type="user", uuid=f"att-{r.get('uuid')}", timestamp=r["timestamp"], sessionId=r.get("sessionId"),
                cwd=r.get("cwd"), attached=a["type"], isMeta=True, origin={"kind": "attachment"},
                message={"role": "user", "content": head + ("\n" + body if body else "")})


_RULES = []   # [rules] once loaded: the participant's sender rules (sender_rules.py), or [None] without any


def sender_rules():
    """The sender rules check-my-setup saved (CCUSAGE_SENDER_RULES, set by skill_run.py), or None."""
    if not _RULES:
        import sender_rules as sr
        _RULES.append(sr.from_env())
    return _RULES[0]


PASTED = re.compile(r"<pasted_content\b[^>]*>(.*?)</pasted_content\b[^>]*>", re.S)


def unwrap_pasted(rec):
    """rec with the tags the Claude desktop app puts around pasted text removed, keeping the text (2026-12-14). A message
    that began with a paste started with <pasted_content ...>, and a message from the person that starts with "<" is not
    counted as theirs (is_human): one participant's 70 pasted decisions counted for nothing. Applied after with_queued,
    so messages sent while the agent was working are covered too. Other records unchanged."""
    if rec.get("type") != "user":
        return rec
    c = (rec.get("message") or {}).get("content")
    if "<pasted_content" not in text_of(c):
        return rec
    if isinstance(c, str):
        new = PASTED.sub(r"\1", c)
    else:
        new = [dict(b, text=PASTED.sub(r"\1", b["text"])) if isinstance(b, dict) and b.get("type") == "text"
               and isinstance(b.get("text"), str) else b for b in c]
    return dict(rec, message=dict(rec["message"], content=new))


def read_transcript(path):
    """A transcript's records, with queued messages added (with_queued); the legacy rule leaves them out, as the team
    snapshot did. The participant's sender rules (sender_rules.py, 2026-12-04) are applied first, to main transcripts
    only (Claude Code's, and Codex threads converted under WORK/codex_projects; not sub-agent runs nor Slack threads), so
    that a message they sent through a message board counts as theirs in every step."""
    recs = jl(path)
    rules = sender_rules()
    if rules and os.sep + "subagents" + os.sep not in path:
        p, work = os.path.abspath(path), os.path.abspath(WORK) + os.sep
        tool = "codex" if p.startswith(os.path.join(work, "codex_projects") + os.sep) else None if p.startswith(work) else "claude_code"
        if tool:
            import sender_rules as sr
            recs = sr.apply(recs, rules, tool)
    return [unwrap_pasted(r) for r in (recs if LEGACY else with_queued(recs))]


RELABELLED = collections.Counter()   # label -> messages in the window that a sender rule relabelled (extract resets it)


def load_session(path, lo, hi, seen=None, n0=(0, 0)):
    """Parse one main transcript (+ its subagents) into episodes and telemetry.
    `seen` (uuids already read from this project directory) drops replayed records; see dedupe().
    `n0`: the numbers the first turn and the first sub-agent run get. A session resumed from another directory has
    a second file under the same session id; extract() passes how many turns and runs the earlier file(s) used, so
    their ids do not repeat."""
    raw = [r for r in read_transcript(path) if not after_cutoff(r)]
    recs = dedupe(raw, seen) if seen is not None else raw
    if not recs:
        return None
    sid = os.path.basename(path)[:-6]
    if sid == os.environ.get("CCUSAGE_SKIP_SESSION"):   # the skill's own session (skill_run.py passes its id): excluded
        return "kit"
    events, turn_durs, versions, seen_msg = [], [], set(), set()
    for r in recs:
        ts = r.get("timestamp")
        if "relabelled" in r and ts and lo <= P(ts) < hi:
            RELABELLED[sender_rules()[r["relabelled"]]["label"]] += 1
        if r.get("version"):
            versions.add(r["version"])
        if r.get("subtype") == "turn_duration" and ts:
            end = P(ts)
            turn_durs.append((end - dt.timedelta(milliseconds=r.get("durationMs", 0)), end))
            continue
        if not ts or r.get("type") not in ("user", "assistant"):
            continue
        m = r.get("message") or {}
        c = m.get("content")
        txt = text_of(c)
        e = dict(ts=P(ts), type=r["type"], text=txt, human=is_human(r, txt), start=turn_initiator(r, txt),
                 notif=isinstance(r.get("origin"), dict) and r["origin"].get("kind") == "task-notification",
                 interrupt="[Request interrupted" in txt, tools=[], errors=0, out_tok=0, cost=0.0,
                 model=m.get("model"))
        if r["type"] == "assistant":
            mid = m.get("id") or r.get("requestId")
            u = m.get("usage") or {}
            if mid not in seen_msg:  # streamed messages repeat usage across records
                seen_msg.add(mid)
                e["out_tok"] = u.get("output_tokens", 0) or 0
                e["cost"] = price(m.get("model"), u) or 0.0
                e["priced"] = price(m.get("model"), u) is not None
            for b in c if isinstance(c, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    inp = b.get("input") or {}
                    e["tools"].append((b.get("name"), inp.get("command") or inp.get("file_path")
                                       or inp.get("description") or ""))
        else:
            for b in c if isinstance(c, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"):
                    e["errors"] += 1
        events.append(e)
    events.sort(key=lambda e: e["ts"])
    # the survey's own session: started in the kit folder, or carrying the marker
    if any(SENTINEL in e["text"] for e in events if e["human"]) or \
            any(is_kit_dir(r["cwd"]) for r in raw if r.get("cwd")):
        return "kit"
    subs = []
    for sp in subagent_files(path):
        if SNAPSHOT and sp not in SNAPSHOT:
            continue  # created after extraction started
        ts, tok, cost, mids, stools, cx, smodels = [], 0, 0.0, set(), collections.Counter(), 0, collections.Counter()
        srecs = [r for r in read_transcript(sp) if not after_cutoff(r)]
        # `seen` is the project directory's uuid set, shared with the main transcripts (as in verify)
        srecs = dedupe(srecs, seen) if seen is not None else srecs
        for r in srecs:
            if r.get("timestamp"):
                ts.append(P(r["timestamp"]))
            if r.get("type") == "assistant":
                m = r.get("message") or {}
                mid = m.get("id") or r.get("requestId")
                if mid not in mids:
                    mids.add(mid)
                    u = m.get("usage") or {}
                    tok += u.get("output_tokens", 0) or 0
                    cost += price(m.get("model"), u) or 0.0
                    if real_model(m.get("model")):
                        smodels[m["model"]] += u.get("output_tokens", 0) or 0
                c = m.get("content")
                for b in c if isinstance(c, list) else []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        stools[b.get("name")] += 1
                        cx += b.get("name") == "Bash" and launches_codex((b.get("input") or {}).get("command", ""))
        if ts:
            sm, st = marks_and_tools(srecs)
            split, sspans = classify_window(min(ts), max(ts), sm, st)
            sub_runtime = runtime_s(min(ts), max(ts), sm)
            aid = next((str(r["agentId"]) for r in srecs if r.get("agentId")), None) or \
                re.sub(r"^agent-|\.jsonl$", "", os.path.basename(sp))
            first = next((text_of((r.get("message") or {}).get("content")) for r in srecs if r.get("type") == "user"), "")
            subs.append(dict(split=split, spans=sspans, runtime=sub_runtime, out_tok=tok, cost=cost, start=min(ts), end=max(ts), agent_id=aid,
                             detail=detail_of(srecs),
                             workflow=os.sep + "workflows" + os.sep in sp, launches=agent_launches(srecs),
                             tool_counts=dict(stools), prompt=first, records=srecs,
                             codex_parent=next((r["codexParentThread"] for r in srecs if r.get("codexParentThread")), None),
                             codex_kind=next((r["codexKind"] for r in srecs if r.get("codexKind")), None),
                             exec_launcher=next((r["execLauncher"] for r in srecs if r.get("execLauncher")), None), path=sp,
                             codex_exec_launches=cx, models=dict(smodels)))
    marks, tools_iv = marks_and_tools(recs)
    hi_idx = [i for i, e in enumerate(events) if e["start"] and lo <= e["ts"] < hi]
    if not hi_idx:
        return None
    stamped = sorted(((P(r["timestamp"]), n) for n, r in enumerate(recs) if r.get("timestamp")))   # for each turn's detail
    stamps, seen_reply = [t for t, _ in stamped], {}
    episodes = []
    for k, i in enumerate(hi_idx):
        j = next((x for x in range(i + 1, len(events)) if events[x]["start"]), len(events))
        turn = events[i:j]
        t0, t1 = events[i]["ts"], (events[j]["ts"] if j < len(events) else None)
        inwin = lambda t: t >= t0 and (t1 is None or t < t1)
        # agent time: each turn (Claude Code's turn_duration records; for old versions, the episode's own
        # first..last record) is split into working / waiting_jobs / waiting_you / idle by classify_window
        # a turn_duration interval is split across the turns it overlaps: a message sent while the agent works starts a
        # turn inside Claude Code's turn, whose one turn_duration record comes at its end (2026-11-26; before, all of it
        # went to the turn holding the end, and the first part showed no agent time)
        windows = [(max(a, t0), b if t1 is None else min(b, t1)) for a, b in turn_durs if b > t0 and (t1 is None or a < t1)]
        timed = bool(windows)
        if not timed:   # no duration record over this turn (an older version, or a turn that was interrupted before it
            windows = [(turn[0]["ts"], turn[-1]["ts"])]   # ended): time it by its own first and last record
        main = dict.fromkeys(BUCKETS_T, 0.0)
        spans = []
        runtime = 0.0
        for a, b in windows:
            split, sp_ = classify_window(a, b, marks, tools_iv)
            runtime += runtime_s(a, b, marks)
            for kk in BUCKETS_T:
                main[kk] += split[kk]
            spans += sp_
        ep_subs = [s for s in subs if inwin(s["start"])]
        for s in ep_subs:
            s["episode"] = f"{sid[:8]}-{n0[0] + k:03d}"
        own = stamped[bisect.bisect_left(stamps, t0):bisect.bisect_left(stamps, t1) if t1 else len(stamped)]
        detail = detail_of([recs[n] for _, n in own], seen_reply)   # the main agent's records in this turn
        for s in ep_subs:
            add_detail(detail, s["detail"])
        sub = {kk: sum(s["split"][kk] for s in ep_subs) for kk in BUCKETS_T}
        tools = collections.Counter(n for e in turn for n, _ in e["tools"])
        cmds = [clip(str(a), 100) for e in turn for n, a in e["tools"] if n == "Bash"][:6]
        edited = sorted({os.path.basename(str(a)) for e in turn for n, a in e["tools"]
                         if n in ("Edit", "Write", "NotebookEdit") and a})[:12]
        last_txt = next((e["text"] for e in reversed(turn) if e["type"] == "assistant" and e["text"].strip()), "")
        episodes.append(dict(
            id=f"{sid[:8]}-{n0[0] + k:03d}", session=sid, ts=t0.isoformat(), prompt=events[i]["text"], initiator=events[i]["start"],
            main_h=main["working"] / 3600, sub_h=sub["working"] / 3600,
            # agent runtime by OpenAI's rule, main agent plus each sub-agent run counted on its own
            runtime_h=(runtime + sum(s.get("runtime", 0.0) for s in ep_subs)) / 3600,
            main_split={kk: v / 3600 for kk, v in main.items()}, sub_split={kk: v / 3600 for kk, v in sub.items()},
            spans=[[a.isoformat(), b.isoformat()] for a, b in spans]
                  + [[a.isoformat(), b.isoformat()] for s in ep_subs for a, b in s["spans"]],
            # the same intervals apart: while a sub-agent runs, the main agent's interval is open too (it has a tool call
            # waiting on the sub-agent), so the two lists overlap by design
            main_spans=[[a.isoformat(), b.isoformat()] for a, b in spans],
            sub_spans=[[a.isoformat(), b.isoformat()] for s in ep_subs for a, b in s["spans"]],
            out_tok=sum(e["out_tok"] for e in turn) + sum(s["out_tok"] for s in ep_subs),
            cost=sum(e["cost"] for e in turn) + sum(s["cost"] for s in ep_subs),
            unpriced=sum(1 for e in turn if e["type"] == "assistant" and e.get("priced") is False),
            notif_turns=sum(e["notif"] for e in turn), interrupts=sum(e["interrupt"] for e in turn),
            tool_counts=dict(tools), bash=cmds, edited=edited, tool_errors=sum(e["errors"] for e in turn),
            models=model_mix(turn),
            subagents=len(ep_subs), agent_tail=tail(last_txt, 400),
            codex_exec_launches=(cx_n := sum(n == "Bash" and launches_codex(a) for e in turn for n, a in e["tools"])
                                 + sum(s["codex_exec_launches"] for s in ep_subs)),
            codex_exec_unlogged=max(0, cx_n - sum(s["codex_kind"] == "exec" for s in ep_subs)),
            timing="turn_duration" if timed else "gap_rule",
            conversation_only=sid.startswith("s"),   # a Claude Tag thread (slack_adapter.py): no tool calls, no cost (2026-11-27)
            detail=detail,   # includes the turn's sub-agents, like out_tok and cost
        ))
    cwds = {r.get("cwd") for r in raw if r.get("cwd")}   # dropped copies may name repos the first copy does not
    return dict(session=sid, episodes=episodes, agents=agent_records(sid, recs, subs, episodes, n0[1]),
                versions=sorted(versions), cwds=sorted(cwds),
                entrypoints=sorted({_vocab(r["entrypoint"]) for r in raw if r.get("entrypoint")}))


def real_model(m):
    """A model name from a reply, leaving out placeholders such as Claude Code's '<synthetic>' local messages."""
    return bool(m) and not str(m).startswith("<")


def model_mix(events):
    """The models that wrote a turn's agent replies: model -> output tokens (each reply counted once)."""
    mix = collections.Counter()
    for e in events:
        if e["type"] == "assistant" and real_model(e.get("model")) and "priced" in e:
            mix[e["model"]] += e["out_tok"]
    return dict(mix)


def agent_records(sid, recs, subs, episodes, first=0):
    """One row per sub-agent run credited to an episode in the window (its time is in that episode's sub_h, as before).
    parent_type: main (launched by the session's main agent), agent (by another sub-agent: parent_agent), workflow
    (a workflow run's agent), or unknown. depth: 1 for runs the main agent or a workflow launched, +1 per nesting level.
    launch_episode: the episode in which the main agent launched it, which can differ from the crediting episode."""
    main_launch = agent_launches(recs)
    child_of = {cid: (s["agent_id"], t) for s in subs for cid, t in s["launches"].items()}
    starts = [(P(e["ts"]), e["id"]) for e in episodes]
    def episode_at(t):
        cur = None
        for t0, eid in starts:
            if t0 <= t:
                cur = eid
        return cur
    info = {}
    texts = {}   # built only if a structured link is missing: tool result texts of the main agent and of each sub-agent
    def found_in(aid, source):
        if source not in texts:
            texts[source] = tool_result_texts(recs if source is None else next(x["records"] for x in subs if x["agent_id"] == source))
        return next((t for t, x in texts[source] if aid in x), None)
    root_thread = sid.split("-", 1)[1] if sid.startswith("x") else None   # Codex session ids: x<hash>-<root thread id>
    sub_ids = {x["agent_id"] for x in subs}
    for s in subs:
        aid = s["agent_id"]
        if s["exec_launcher"]:   # a `codex exec` run matched by time to the Claude Code agent that launched it
            info[aid] = ("main", None, s["start"]) if s["exec_launcher"] == "main" else \
                ("agent", s["exec_launcher"], s["start"]) if s["exec_launcher"] in sub_ids else ("unknown", None, None)
        elif s["codex_parent"]:   # Codex: the parent thread is recorded explicitly
            info[aid] = ("main", None, s["start"]) if s["codex_parent"] == root_thread else \
                ("agent", s["codex_parent"], s["start"]) if s["codex_parent"] in sub_ids else ("unknown", None, None)
        elif aid in main_launch:
            info[aid] = ("main", None, main_launch[aid])
        elif aid in child_of:
            info[aid] = ("agent",) + child_of[aid]
        elif s["workflow"]:
            info[aid] = ("workflow", None, None)
        elif found_in(aid, None):
            info[aid] = ("main", None, found_in(aid, None))
        else:
            hit = next(((x["agent_id"], found_in(aid, x["agent_id"])) for x in subs
                        if x["agent_id"] != aid and found_in(aid, x["agent_id"])), None)
            info[aid] = ("agent",) + hit if hit else ("unknown", None, None)
    def depth(aid, n=0):
        kind, parent, _ = info.get(aid, ("unknown", None, None))
        return n + 1 if kind != "agent" or parent not in info or n > 20 else depth(parent, n + 1)
    out = []
    for s in sorted((s for s in subs if s.get("episode")), key=lambda s: s["start"]):
        kind, parent, launched = info[s["agent_id"]]
        out.append(dict(
            id=f"{sid[:8]}-a{first + len(out):03d}", agent_id=s["agent_id"], session=sid, initiator="agent",
            kind="workflow" if s["workflow"] else {"exec": "codex_exec", "guardian": "guardian"}.get(s["codex_kind"], "subagent"),
            parent_type=kind, parent_agent=parent, depth=depth(s["agent_id"]),
            launch_ts=launched.isoformat() if launched else None,
            launch_episode=episode_at(launched) if kind == "main" else None, episode=s["episode"],
            start=s["start"].isoformat(), end=s["end"].isoformat(), working_h=s["split"]["working"] / 3600,
            runtime_h=s.get("runtime", 0.0) / 3600,
            split={kk: v / 3600 for kk, v in s["split"].items()}, out_tok=s["out_tok"], cost=s["cost"],
            tool_counts=s["tool_counts"], launches=len(s["launches"]), codex_exec_launches=s["codex_exec_launches"], prompt=s["prompt"],
            models=s.get("models", {}), detail=s["detail"], spans=[[a.isoformat(), b.isoformat()] for a, b in s["spans"]],
            path=s["path"]))   # local only: where the run's transcript is, for the sub-agent task judge
    return out


def kit_session_start():
    """When the respondent typed /start: the first record of the newest session run from the kit folder.
    Everything after that moment is ignored, so the survey's own activity can't leak into the numbers."""
    best = None
    for root in roots():
        for f in glob.glob(root + "/*/*.jsonl"):
            first = None
            for line in itertools.islice(iter_lines(f), 50):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("cwd") and is_kit_dir(r["cwd"]) and r.get("timestamp"):
                    first = P(r["timestamp"])
                    break
            if first and (best is None or first > best):
                best = first
    return best.replace(microsecond=0) if best else None


def extract(args):
    global CUTOFF
    CUTOFF = kit_session_start() or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    if PIN_CUTOFF is not None:
        CUTOFF = min(CUTOFF, PIN_CUTOFF)
    RELABELLED.clear()
    for root in roots():
        for f in glob.glob(root + "/*/*.jsonl"):
            for g in [f] + subagent_files(f):
                SNAPSHOT[g] = os.path.getsize(g)
    today = CUTOFF.date()
    w = CFG["window"]  # until=null -> through today (UTC); the window is the `days` whole UTC days ending there
    until = dt.date.fromisoformat(w["until"]) if w["until"] else today + dt.timedelta(days=1)
    since = until - dt.timedelta(days=w["days"])
    lo = dt.datetime.combine(since, dt.time(), dt.timezone.utc)
    hi = dt.datetime.combine(until, dt.time(), dt.timezone.utc)
    os.makedirs(WORK, exist_ok=True)
    sessions, kit_sessions, used, by_id = [], 0, {}, {}
    for root in roots():
        # one uuid set for every project directory: a fork or a resumed session replays its parent's
        # history, and a resume started from another directory lands in another project directory
        seen = set()
        for path in main_files(root):
            if path not in SNAPSHOT:
                continue  # created after extraction started
            s = load_session(path, lo, hi, seen, used.get(os.path.basename(path)[:-6][:8], (0, 0)))
            if s == "kit":
                kit_sessions += 1
            elif s:
                # ids are <first 8 characters of the session id>-<number>: keep one numbering per prefix
                a, b = used.get(s["session"][:8], (0, 0))
                used[s["session"][:8]] = (a + len(s["episodes"]), b + len(s["agents"]))
                same = by_id.get(s["session"])
                if same:   # a second file of the same session (resumed from another directory): one session
                    same["episodes"] += s["episodes"]
                    same["agents"] += s["agents"]
                    for k in ("versions", "cwds", "entrypoints"):
                        same[k] = sorted(set(same[k]) | set(s[k]))
                else:
                    by_id[s["session"]] = s
                    sessions.append(s)
    eps = [e for s in sessions for e in s["episodes"]]
    assert len({e["id"] for e in eps}) == len(eps), "extract: two turns got the same id"
    if not eps:
        raise SystemExit(f"extract: no Claude Code prompts found in {roots()} between {since} and {until} (UTC). "
                         "Nothing to measure — check CLAUDE_CONFIG_DIR, or whether this machine is where you use Claude Code.")
    with open(os.path.join(WORK, "episodes.jsonl"), "w") as fh:
        for e in eps:
            fh.write(json.dumps(e) + "\n")
    agents = [a for s in sessions for a in s["agents"]]
    with open(os.path.join(WORK, "agents.jsonl"), "w") as fh:
        for a in agents:
            fh.write(json.dumps(a) + "\n")
    with open(os.path.join(WORK, "sessions.jsonl"), "w") as fh:   # per session: client versions and how it was started
        for s in sessions:
            fh.write(json.dumps(dict(session=s["session"], versions=s["versions"], entrypoints=s["entrypoints"])) + "\n")
    json.dump(SNAPSHOT, open(os.path.join(WORK, "snapshot.json"), "w"))  # local only
    print(f"extract: cutoff {CUTOFF.isoformat()} ("
          + ("pinned by --until" if CUTOFF == PIN_CUTOFF else "when /start was typed" if kit_session_start() else "now") + ")")
    meta = dict(since=since.isoformat(), until=until.isoformat(), extracted_at=CUTOFF.isoformat(), sessions=len(sessions),
                kit_sessions_excluded=kit_sessions, episodes=len(eps),
                cc_versions=sorted({v for s in sessions for v in s["versions"]}),
                legacy_episodes=LEGACY, episodes_by_initiator=dict(collections.Counter(e["initiator"] for e in eps)),
                sessions_without_person_prompt=sum(not any(e["initiator"] == "person" for e in s["episodes"]) for s in sessions),
                sender_rules=dict(rules=len(sender_rules()), relabelled={k: RELABELLED.get(k, 0) for k in ("person", "agent", "script")})
                if sender_rules() else None,
                agents=len(agents), agents_by_parent=dict(collections.Counter(a["parent_type"] for a in agents)),
                agents_max_depth=max((a["depth"] for a in agents), default=0),
                agents_by_kind=dict(collections.Counter(a["kind"] for a in agents)),
                codex_exec_launches=sum(e.get("codex_exec_launches", 0) for e in eps),
                codex_exec_unlogged=sum(e.get("codex_exec_unlogged", 0) for e in eps),
                cwds=sorted({c for s in sessions for c in s["cwds"]}))
    json.dump(meta, open(os.path.join(WORK, "meta.json"), "w"), indent=1)
    print(f"extract: {len(sessions)} sessions, {len(eps)} episodes, window {since}..{until} (UTC)")
    print(f"extract: turns started by {meta['episodes_by_initiator']}; {len(agents)} sub-agent runs "
          f"(parents: {meta['agents_by_parent']}, deepest nesting {meta['agents_max_depth']})")



# ---------------------------------------------------------------- preflight

def preflight(args):
    """Fail in seconds, not after 20 minutes: environment, data, and one real judge call."""
    problems = []
    if sys.version_info < (3, 9):
        problems.append(f"Python {sys.version.split()[0]} is too old; need >= 3.9")
    if os.name == "nt":
        problems.append("native Windows is not supported; run inside WSL")
    claude = shutil.which("claude")
    if not claude:
        problems.append("`claude` CLI not found on PATH")
    for var in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        if os.environ.get(var):
            problems.append(f"{var} is set: the judge model id {JUDGE_MODEL!r} is an Anthropic API id; "
                            "tell the organisers which provider you use")
    n_files = sum(len(glob.glob(r + "/*/*.jsonl")) for r in roots())
    if n_files == 0:
        problems.append(f"no Claude Code transcripts under {roots()}")
    if problems:
        raise SystemExit("preflight FAILED:\n  - " + "\n  - ".join(problems))
    ver = subprocess.run([claude, "--version"], capture_output=True, text=True).stdout.strip()
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("preflight: note — ANTHROPIC_API_KEY is set, so judge calls bill that API key, not your Claude plan")
    try:
        cmd = ["claude", "-p", "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "project",
               "--model", JUDGE_MODEL, "--effort", JUDGE_EFFORT, "--tools", "", "--system-prompt", "Reply with ok.",
               "--json-schema", json.dumps({"type": "object", "additionalProperties": False, "required": ["ok"],
                                            "properties": {"ok": {"type": "boolean"}}}), "--output-format", "json"]
        os.makedirs("/tmp/ccusage-judge", exist_ok=True)
        r = subprocess.run(cmd, input="ok?", capture_output=True, text=True, timeout=180, cwd="/tmp/ccusage-judge")
        d = json.loads(r.stdout) if r.returncode == 0 else {}
        if r.returncode != 0 or d.get("is_error") or not d.get("structured_output"):
            raise RuntimeError((r.stderr or r.stdout or str(d.get("result")))[-400:])
    except Exception as ex:
        raise SystemExit(f"preflight FAILED: test judge call with {JUDGE_MODEL} ({JUDGE_EFFORT}) did not work "
                         f"(Claude Code {ver}).\n  Likely causes: Claude Code too old (run `claude update`), not "
                         f"logged in, no access to {JUDGE_MODEL} on your plan, or no network.\n  Detail: {ex}")
    print(f"preflight: ok — Python {sys.version.split()[0]}, Claude Code {ver}, {n_files} transcript files, "
          f"judge {JUDGE_MODEL} ({JUDGE_EFFORT}) reachable")


# ---------------------------------------------------------------- judge

JUDGE_SYSTEM = """You are a careful research-methods rater. You read condensed Claude Code session logs from an AI researcher and (1) split the session into tasks, (2) label each task. Your labels feed a study measuring how much AI R&D work Claude Code leads, comparable to Anthropic's "Claude leads X% of AI R&D work" (Epoch AI automation levels) and OpenAI's task success / intervention metrics.

INPUT: numbered episodes in time order. An episode = one prompt the researcher typed + the agent's activity until their next prompt (tool counts, sample shell commands, files edited, tool errors, interrupts, background-notification turns, agent minutes, tail of the agent's last message).

TASKS: a task is one coherent goal (e.g. "fix the eval OOM and rerun", "write the results section", "design the dose sweep"). Group consecutive episodes; a task usually spans several. Every episode belongs to exactly one task; tasks are contiguous, non-overlapping, and together cover all episodes in order. Short replies ("yes", "status?") belong to the surrounding task. If the first task continues work from the previous chunk (context given), set continues_previous=true on it.

LABELS per task:
- phase (Epoch AI R&D lifecycle): Decide = what to work on / continue / allocate; Design = research ideas, experiment designs, engineering specs; Build = code, datasets, infrastructure; Run = training/eval/data-gen runs, hardware, pods, serving, monitoring; Analyze = results, models, reading external work/papers; Communicate = write-ups, figures for others, status, PR descriptions, docs.
- al (automation level, how the work was actually done):
  1 minimal = Claude used for a trivial side lookup; the researcher did the task.
  2 assists = the researcher does the work; Claude answers questions, explains, makes small edits.
  3 collaborates = Claude does large chunks under close human direction: the researcher specifies steps, diagnoses problems, supplies fixes, or redirects often, staying actively engaged.
  4 leads = from a high-level request Claude does most of the task end-to-end, including handling surprises (errors, failed runs) itself; the researcher supervises — approvals, status checks, occasional nudges.
  5 autonomous = no human in the loop beyond kickoff; outcome accepted without the researcher checking. Rare.
  Key 3-vs-4 test: when something went wrong, who figured out what to do?
- success: yes = the goal was achieved per log evidence (run completed, fix verified, doc written, question answered); partial; no; unclear = no evidence either way.
- interventions: number of researcher prompts after the task started that correct, redirect, or supply a diagnosis/missing information, plus interrupts. Approvals, status checks and new sub-requests are not interventions.
- human_time: how long a skilled researcher would need for this task without AI: <1h, 1-4h, 4-8h, 1-3d, >3d.
- title: neutral 4-10 word description of the task (no judgement words).
- rationale: one sentence of evidence for al and success."""

TASK_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["tasks"],
    "properties": {"tasks": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["first_episode", "last_episode", "continues_previous", "title", "phase", "al",
                     "success", "interventions", "human_time", "rationale"],
        "properties": {
            "first_episode": {"type": "integer"}, "last_episode": {"type": "integer"},
            "continues_previous": {"type": "boolean"}, "title": {"type": "string"},
            "phase": {"type": "string", "enum": PHASES}, "al": {"type": "integer", "enum": ALS},
            "success": {"type": "string", "enum": SUCCESS}, "interventions": {"type": "integer"},
            "human_time": {"type": "string", "enum": BUCKETS}, "rationale": {"type": "string"}}}}}}


def render(chunk, prev_title):
    out = [f"Context — previous chunk of this session ended with task: {prev_title or '(none; session start)'}\n"]
    for n, e in enumerate(chunk, 1):
        tc = ", ".join(f"{k}×{v}" for k, v in sorted(e["tool_counts"].items(), key=lambda x: -x[1]))
        out.append(
            f"### Episode {n} — {e['ts'][:16]}Z\n"
            f"PROMPT: {clip(e['prompt'], 800, 200)}\n"
            f"AGENT: {e['main_h']*60:.0f} min main + {e['sub_h']*60:.0f} min subagents ({e['subagents']}); "
            f"tools: {tc or 'none'}; tool errors: {e['tool_errors']}; interrupts: {e['interrupts']}\n"
            + (f"SHELL: {' | '.join(e['bash'])}\n" if e["bash"] else "")
            + (f"EDITED: {', '.join(e['edited'])}\n" if e["edited"] else "")
            + f"AGENT LAST MESSAGE (tail): {e['agent_tail'] or '(none)'}")
    return "\n\n".join(out)


def call_judge(prompt):
    cmd = ["claude", "-p", "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "project",
           "--model", JUDGE_MODEL, "--effort", JUDGE_EFFORT, "--tools", "", "--system-prompt", JUDGE_SYSTEM,
           "--json-schema", json.dumps(TASK_SCHEMA), "--output-format", "json"]
    os.makedirs("/tmp/ccusage-judge", exist_ok=True)
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=CFG["judge"]["timeout_seconds"], cwd="/tmp/ccusage-judge")
    if r.returncode != 0:
        raise RuntimeError(f"claude -p failed ({r.returncode}): {r.stderr[-500:]}")
    d = json.loads(r.stdout)
    if d.get("is_error") or not d.get("structured_output"):
        raise RuntimeError(f"judge error: {str(d.get('result'))[:300]}")
    return d["structured_output"]["tasks"], d.get("total_cost_usd", 0.0)


def fix_cover(tasks, n):
    """Force tasks to be a contiguous cover of 1..n (judge occasionally leaves gaps)."""
    tasks = sorted(tasks, key=lambda t: t["first_episode"])
    out, nxt = [], 1
    for t in tasks:
        a, b = max(t["first_episode"], nxt), min(t["last_episode"], n)
        if b < a:
            continue
        if a > nxt and out:
            out[-1]["last_episode"] = a - 1
        elif a > nxt:
            a = nxt
        t["first_episode"], t["last_episode"] = a, b
        out.append(t)
        nxt = b + 1
    if out and nxt <= n:
        out[-1]["last_episode"] = n
    return out


def judge_chunk(key, chunk, prev_title):
    err = None
    for _ in range(CFG["judge"]["attempts_per_call"]):
        try:
            tasks, cost = call_judge(render(chunk, prev_title))
            tasks = fix_cover(tasks, len(chunk))
            if tasks:
                return tasks, cost
        except Exception as ex:  # retried; surfaced after the last attempt
            err = ex
    raise RuntimeError(f"judge failed on {key}: {err}")


def judge(args):
    eps = jl(os.path.join(WORK, "episodes.jsonl"))
    by_s = collections.defaultdict(list)
    for e in eps:
        by_s[e["session"]].append(e)
    done_path = os.path.join(WORK, "judged.jsonl")
    done = {r["key"]: r for r in jl(done_path)} if os.path.exists(done_path) else {}
    # a session's chunks run in order so each sees the previous chunk's last task
    plans = [[(f"{sid}:{i}", se[i:i + CHUNK]) for i in range(0, len(se), CHUNK)] for sid, se in by_s.items()]
    # drop cached chunks whose episodes changed (new prompts, shifted window) so labels never attach to the wrong episodes
    want = {k: [e["id"] for e in c] for plan in plans for k, c in plan}
    done = {k: r for k, r in done.items() if want.get(k) == r["episode_ids"]}
    with open(done_path, "w") as fh:
        for r in done.values():
            fh.write(json.dumps(r) + "\n")

    def run_session(chunks):
        prev, spent = None, 0.0
        for key, chunk in chunks:
            if key in done:
                prev = done[key]["tasks"][-1]["title"]
                continue
            tasks, cost = judge_chunk(key, chunk, prev)
            with open(done_path, "a") as fh:
                fh.write(json.dumps(dict(key=key, episode_ids=[e["id"] for e in chunk], tasks=tasks, cost=cost)) + "\n")
            prev, spent = tasks[-1]["title"], spent + cost
        return spent

    todo = sum(1 for p in plans for k, _ in p if k not in done)
    print(f"judge: {todo} chunk(s) to label with {JUDGE_MODEL} (resumable; already done: {len(done)})")
    with cf.ThreadPoolExecutor(CFG["judge"]["parallel_calls"]) as ex:
        spent = sum(ex.map(run_session, plans))
    print(f"judge: done; judge usage this run ≈ ${spent:.2f} at API prices")


# ---------------------------------------------------------------- aggregate

def build_tasks():
    eps = {e["id"]: e for e in jl(os.path.join(WORK, "episodes.jsonl"))}
    judged = sorted(jl(os.path.join(WORK, "judged.jsonl")),
                    key=lambda r: (r["key"].split(":")[0], int(r["key"].split(":")[1])))
    tasks = []
    for r in judged:
        for t in r["tasks"]:
            ids = r["episode_ids"][t["first_episode"] - 1:t["last_episode"]]
            if t["continues_previous"] and tasks and tasks[-1]["session"] == eps[ids[0]]["session"]:
                tasks[-1]["episode_ids"] += ids  # merge across chunk boundary; keep the earlier labels
                continue
            tasks.append(dict(t, episode_ids=list(ids), session=eps[ids[0]]["session"]))
    for n, t in enumerate(tasks):
        te = [eps[i] for i in t["episode_ids"]]
        t.update(task_id=f"T{n:04d}", prompts=len(te), start=te[0]["ts"], first_prompt=te[0]["prompt"],
                 agent_h=sum(e["main_h"] + e["sub_h"] for e in te), episode_ts=[e["ts"] for e in te])
    return eps, tasks


def git_commits(meta):
    """Your commits in repos your sessions worked in, and how many carry a Claude co-author trailer."""
    seen, tot, claude = set(), 0, 0
    if not shutil.which("git"):
        return 0, 0  # reported as null share
    for c in meta["cwds"]:
        if not os.path.isdir(c):
            continue
        r = subprocess.run(["git", "-C", c, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if r.returncode or r.stdout.strip() in seen:
            continue
        root = r.stdout.strip()
        seen.add(root)
        email = subprocess.run(["git", "-C", root, "config", "user.email"], capture_output=True, text=True).stdout.strip()
        base = ["git", "-C", root, "log", "--all", f"--since={meta['since']}", f"--until={meta['until']}", "--format=%H"]
        if email:
            base.append(f"--author={email}")
        tot += len(set(subprocess.run(base, capture_output=True, text=True).stdout.split()))
        claude += len(set(subprocess.run(base + ["-i", "--grep=Co-Authored-By: Claude"],
                                         capture_output=True, text=True).stdout.split()))
    return tot, claude


def person_week_weights(tasks):
    """Anthropic's rule: each active week = 1 unit, split evenly across the tasks worked that week."""
    per_week = collections.defaultdict(list)
    for t in tasks:
        for wk in {P(s).isocalendar()[:2] for s in t["episode_ts"]}:
            per_week[wk].append(t["task_id"])
    w = collections.Counter()
    for ids in per_week.values():
        for i in ids:
            w[i] += 1 / len(ids)
    tot = sum(w.values()) or 1
    return {i: w[i] / tot for i in (t["task_id"] for t in tasks)}


def aggregate(args):
    meta = json.load(open(os.path.join(WORK, "meta.json")))
    eps, tasks = build_tasks()
    ep = list(eps.values())
    active = len({e["ts"][:10] for e in ep}) or 1
    tot = lambda who, kk: sum(e[who][kk] for e in ep)
    working = tot("main_split", "working") + tot("sub_split", "working")
    waiting = tot("main_split", "waiting_jobs") + tot("sub_split", "waiting_jobs")
    pts = sorted(((P(t), d) for e in ep for a, b in e["spans"] for t, d in ((a, 1), (b, -1))),
                 key=lambda x: (x[0], -x[1]))
    k, peak = 0, collections.Counter()
    for t, d in pts:
        k += d
        peak[t.date()] = max(peak[t.date()], k)
    commits, claude_commits = git_commits(meta)
    w = person_week_weights(tasks)
    since, until = dt.date.fromisoformat(meta["since"]), dt.date.fromisoformat(meta["until"])
    weekdays = sum((since + dt.timedelta(i)).weekday() < 5 for i in range((until - since).days))
    daily = collections.defaultdict(lambda: [0.0, 0.0, 0, 0.0])  # + one waiting value appended per episode
    for e in ep:
        d = daily[e["ts"][:10]]
        d[0] += e["main_split"]["working"]; d[1] += e["sub_split"]["working"]; d[2] += 1; d[3] += e["cost"]
        d.append(e["main_split"]["waiting_jobs"] + e["sub_split"]["waiting_jobs"])
    phase_w = lambda p: sum(w[t["task_id"]] for t in tasks if t["phase"] == p)
    result = dict(
        schema_version=SCHEMA_VERSION, kit_version=KIT_VERSION, study_id=STUDY_ID,
        judge_model=JUDGE_MODEL, judge_effort=JUDGE_EFFORT,
        config_sha256=hashlib.sha256(open(os.path.join(HERE, "study_config.json"), "rb").read()).hexdigest()[:16],
        run_id=hashlib.sha256(os.urandom(16)).hexdigest()[:12],
        window=dict(since=meta["since"], until=meta["until"], tz="UTC", active_days=active, weekdays=weekdays),
        n=dict(sessions=meta["sessions"], prompts=len(ep), tasks=len(tasks),
               prompts_by_initiator={k: sum(e.get("initiator", "person") == k for e in ep) for k in INITIATORS}),
        pct_claude_leads=round(100 * sum(w[t["task_id"]] for t in tasks if t["al"] >= 4), 1),
        pct_claude_collaborates_or_more=round(100 * sum(w[t["task_id"]] for t in tasks if t["al"] >= 3), 1),
        al_distribution={str(a): round(100 * sum(w[t["task_id"]] for t in tasks if t["al"] == a), 1) for a in ALS},
        agent_hours_working=round(working, 2),
        agent_hours_waiting=round(waiting, 2),
        agent_hours_waiting_on_you=round(tot("main_split", "waiting_you") + tot("sub_split", "waiting_you"), 2),
        agent_hours_idle_excluded=round(tot("main_split", "idle") + tot("sub_split", "idle"), 2),
        agent_hours_split={who: {kk: round(tot(key, kk), 2) for kk in BUCKETS_T}
                           for who, key in (("main", "main_split"), ("subagents", "sub_split"))},
        agent_hours_working_per_active_day=round(working / active, 2),
        agent_workdays_per_workday={
            "working": dict(per_active_day=round(working / HOURS_PER_WORKDAY / active, 3),
                            per_weekday=round(working / HOURS_PER_WORKDAY / max(weekdays, 1), 3)),
            "working_plus_waiting": dict(per_active_day=round((working + waiting) / HOURS_PER_WORKDAY / active, 3),
                                         per_weekday=round((working + waiting) / HOURS_PER_WORKDAY / max(weekdays, 1), 3))},
        max_concurrent_agents=max(peak.values(), default=0),
        spend_usd_total=round(sum(e["cost"] for e in ep), 2),
        spend_usd_per_active_day=round(sum(e["cost"] for e in ep) / active, 2),
        output_tokens_total=sum(e["out_tok"] for e in ep),
        interrupts=sum(e["interrupts"] for e in ep),
        commits_total=commits, commits_claude_coauthored=claude_commits,
        pct_commits_claude_coauthored=round(100 * claude_commits / commits, 1) if commits else None,
        daily=[dict(day=k, working_main=round(v[0], 2), working_subagents=round(v[1], 2),
                    waiting=round(sum(v[4:]), 2), prompts=v[2],
                    spend_usd=round(v[3], 2), max_concurrent_agents=peak.get(dt.date.fromisoformat(k), 0))
               for k, v in sorted(daily.items())],
        by_phase={p: dict(tasks=sum(t["phase"] == p for t in tasks),
                          pct_of_work=round(100 * phase_w(p), 1),
                          al_mix={str(a): (round(100 * sum(w[t["task_id"]] for t in tasks if t["phase"] == p and t["al"] == a)
                                                 / phase_w(p), 1) if phase_w(p) else 0) for a in ALS},
                          pct_claude_leads=(round(100 * sum(w[t["task_id"]] for t in tasks if t["phase"] == p and t["al"] >= 4)
                                                  / sum(w[t["task_id"]] for t in tasks if t["phase"] == p), 1)
                                            if any(t["phase"] == p for t in tasks) else None)) for p in PHASES},
        validation=None,
    )
    out = os.path.join(HERE, "result.json")
    if os.path.exists(out):
        result["validation"] = json.load(open(out)).get("validation")
    json.dump(result, open(out, "w"), indent=1)
    with open(os.path.join(WORK, "tasks_local.jsonl"), "w") as fh:  # local only: titles never leave the machine
        for t in tasks:
            fh.write(json.dumps({k: t[k] for k in ("task_id", "title", "phase", "al", "start", "prompts",
                                                   "agent_h", "first_prompt")}) + "\n")
    summary(result)


def summary(r):
    print(f"\n=== ccusage {r['window']['since']} .. {r['window']['until']}: {r['n']['tasks']} tasks, "
          f"{r['n']['prompts']} prompts, {r['window']['active_days']} active days ===")
    print(f"Claude leads (AL4+) {r['pct_claude_leads']}% of work   collaborates or more (AL3+) "
          f"{r['pct_claude_collaborates_or_more']}%   AL distribution {r['al_distribution']}")
    print(f"Agent working h: {r['agent_hours_working']} (+ waiting on jobs {r['agent_hours_waiting']}, "
          f"waiting on you {r['agent_hours_waiting_on_you']}, idle excluded {r['agent_hours_idle_excluded']})")
    print(f"Agent working h per active day: {r['agent_hours_working_per_active_day']}   "
          f"max concurrent agents: {r['max_concurrent_agents']}   "
          f"spend/active day: ${r['spend_usd_per_active_day']}   "
          f"commits co-authored by Claude: {r['pct_commits_claude_coauthored']}%")
    for p, v in r["by_phase"].items():
        if v["pct_claude_leads"] is not None:
            print(f"  {p:12} {v['pct_of_work']:5.1f}% of work, Claude leads {v['pct_claude_leads']:.0f}%")
    if r.get("validation"):
        print("Validation:", r["validation"])


# ---------------------------------------------------------------- verify (independent re-implementation)

def verify(args):
    """Recompute key metrics with separate, deliberately plain code (not the extractor's functions) from the
    raw transcripts, using the same snapshot cutoff, and compare with result.json."""
    meta = json.load(open(os.path.join(WORK, "meta.json")))
    res = json.load(open(os.path.join(HERE, "result.json")))
    since = dt.datetime.fromisoformat(meta["since"] + "T00:00:00+00:00")
    until = dt.datetime.fromisoformat(meta["until"] + "T00:00:00+00:00")
    cut = dt.datetime.fromisoformat(meta["extracted_at"])

    SNAPSHOT.clear()
    SNAPSHOT.update(json.load(open(os.path.join(WORK, "snapshot.json"))))

    def rows(path):
        out = []
        if path not in SNAPSHOT:
            return out  # created after extraction
        for line in read_lines(path):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("timestamp") and P(r["timestamp"]) > cut:
                continue
            out.append(r)
        return out

    def kind_of(r):
        o = r.get("origin") if isinstance(r.get("origin"), dict) else {}
        if r["type"] == "assistant":
            return "A"
        if o.get("kind") == "task-notification":
            return "N"
        return "H" if is_human(r, text_of((r.get("message") or {}).get("content"))) else "O"

    def starts_turn(r):
        """Spec B3 (turn starts): typed prompts, plus turns started by a script, a schedule or another agent. Attachments
        are turned into user messages first (as_message)."""
        if r.get("type") != "user":
            return False
        txt = text_of((r.get("message") or {}).get("content"))
        if LEGACY:
            return is_human(r, txt)
        if r.get("isCompactSummary") or not txt.strip():
            return False
        origin = r.get("origin") if isinstance(r.get("origin"), dict) else {}
        if r.get("turnOrigin") in ("sdk", "scheduled", "peer"):
            return True                       # also when isMeta: not typed by the person, but it starts a turn
        if r.get("isMeta"):
            return False
        if origin.get("kind") == "peer":
            return True
        if r.get("turnOrigin") in ("task_notification", "system", "host_synthetic"):
            return False
        return is_human(r, txt)

    def tool_calls(records):
        opened, calls = {}, []
        for r in records:
            if not r.get("timestamp") or r.get("type") not in ("user", "assistant"):
                continue
            content = (r.get("message") or {}).get("content")
            for blk in content if isinstance(content, list) else []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_use":
                    opened[blk.get("id")] = (P(r["timestamp"]), blk.get("name"))
                if blk.get("type") == "tool_result" and blk.get("tool_use_id") in opened:
                    t_start, name = opened.pop(blk["tool_use_id"])
                    calls.append((t_start, P(r["timestamp"]), name))
        return calls

    def working_waiting(a, b, records, calls):
        """Seconds (working, waiting_jobs) in [a, b], applying the spec's eight rules in order."""
        kinds = {}
        for r in records:
            if r.get("timestamp") and r.get("type") in ("user", "assistant"):
                t = P(r["timestamp"])
                if a <= t <= b:
                    kinds.setdefault(t, set()).add(kind_of(r))
        times = sorted(set([a, b]) | set(kinds))
        work = wait = 0.0
        for i in range(len(times) - 1):
            p_, q = times[i], times[i + 1]
            seg = (q - p_).total_seconds()
            if seg <= 0:
                continue
            covering = [c for c in calls if c[0] <= p_ and c[1] >= q]
            ends = kinds.get(q, set())
            if any(c[2] in ("AskUserQuestion", "ExitPlanMode") for c in covering):
                continue                                    # waiting on the person
            if any(c[2] == "Bash" and (c[1] - c[0]).total_seconds() > 300 for c in covering):
                wait += seg
            elif covering:
                work += seg
            elif "A" in ends and seg <= WORK_GAP_S:
                work += seg
            elif "N" in ends:
                wait += seg
            elif "H" in ends:
                continue                                    # waiting on the person
            elif seg <= WORK_GAP_S:
                work += seg
        return work, wait

    def out_tokens(records):
        seen, n = set(), 0
        for r in records:
            if r.get("type") != "assistant":
                continue
            m = r.get("message") or {}
            key = m.get("id") or r.get("requestId")
            if key in seen:
                continue
            seen.add(key)
            n += (m.get("usage") or {}).get("output_tokens", 0) or 0
        return n

    prompts, days, main_w, main_q, sub_w, toks = 0, set(), 0.0, 0.0, 0.0, 0
    for root in roots():
      seen = set()   # one uuid set across all project directories, as in extract

      def fresh(records):  # first copy of a uuid wins, across all files of all project directories
          out = []
          for r in records:
              u = r.get("uuid")
              if u is not None:
                  if u in seen:
                      continue
                  seen.add(u)
              out.append(r)
          return out

      for f in main_files(root):
          recs = fresh(rows(f))
          if any(r.get("type") == "user" and SENTINEL in text_of((r.get("message") or {}).get("content"))
                 and is_human(r, text_of((r.get("message") or {}).get("content"))) for r in recs) or \
                  any(is_kit_dir(r["cwd"]) for r in recs if r.get("cwd")):
              continue
          typed = {text_of((r.get("message") or {}).get("content")).strip()[:200] for r in recs if r.get("type") == "user"}
          shown_attachments = ("file", "edited_text_file", "selected_lines_in_ide", "opened_file_in_ide", "plan_file_reference",
                               "pdf_reference")

          def as_message(r, at):
              """Spec B3b: a message delivered while the agent worked (queued_command attachment) or text the agent was given
              as an attachment counts as a user message where it sits in the file. The person's own (origin human, not a
              copy of a message also written as a user record) can start a turn; the rest cannot."""
              a = r.get("attachment") if r.get("type") == "attachment" else None
              if LEGACY or not isinstance(a, dict) or not r.get("timestamp"):
                  return None
              if a.get("type") in shown_attachments:
                  return {"type": "user", "timestamp": at, "isMeta": True, "message": {"content": a.get("type")}}
              if a.get("type") != "queued_command":
                  return None
              o = a.get("origin")
              kind = o.get("kind") if isinstance(o, dict) else o
              p = a.get("prompt")
              t = (p if isinstance(p, str) else text_of(p)).strip()
              if not t or (kind == "human" and t[:200] in typed):
                  return None
              own = kind == "human" and not a.get("isMeta")
              return {"type": "user", "timestamp": at, "isMeta": not own, "origin": {"kind": kind}, "message": {"content": t}}
          seen_ts, placed = "", []
          for r in recs:
              ts = r.get("timestamp") or ""
              if ts > seen_ts:
                  at = ts
              elif seen_ts:   # one millisecond after the latest record so far, so it never ties with it
                  t = P(seen_ts) + dt.timedelta(milliseconds=1)
                  at = t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
              else:
                  at = ts
              m = as_message(r, at)
              if ts:
                  seen_ts = max(seen_ts, ts)
              placed.append(r)
              if m:
                  placed.append(m)
                  seen_ts = max(seen_ts, at)
          recs = placed   # the time split below reads the same records
          ev = sorted([r for r in recs if r.get("timestamp") and r.get("type") in ("user", "assistant")],
                      key=lambda r: P(r["timestamp"]))
          calls = tool_calls(recs)
          turns = [(P(r["timestamp"]) - dt.timedelta(milliseconds=r.get("durationMs", 0)), P(r["timestamp"]))
                   for r in recs if r.get("subtype") == "turn_duration" and r.get("timestamp")]
          subs = []
          sdir = f[:-6] + "/subagents"   # plain subagents, then workflow agents (not a run's journal.jsonl)
          for sp in sorted(glob.glob(sdir + "/*.jsonl")) + sorted(glob.glob(sdir + "/workflows/*/agent-*.jsonl")) \
                  + sorted(EXTRA_SUBS.get(os.path.basename(f)[:-6], [])):
              sr = fresh(rows(sp))
              st = [P(r["timestamp"]) for r in sr if r.get("timestamp")]
              if st:
                  subs.append((min(st), max(st), sr))
          hidx = [i for i, r in enumerate(ev) if starts_turn(r)]
          in_window_idx = set()
          for n, i in enumerate(hidx):
              t0 = P(ev[i]["timestamp"])
              if not since <= t0 < until:
                  continue
              j = hidx[n + 1] if n + 1 < len(hidx) else len(ev)
              t1 = P(ev[j]["timestamp"]) if j < len(ev) else None
              inside = lambda t: t >= t0 and (t1 is None or t < t1)
              prompts += 1
              days.add(t0.date())
              wins = [(max(a, t0), b if t1 is None else min(b, t1)) for a, b in turns if b > t0 and (t1 is None or a < t1)] \
                  if turns else [(t0, P(ev[j - 1]["timestamp"]))]   # spec: a turn's share of each turn_duration interval
              for a, b in wins:
                  w, q = working_waiting(a, b, recs, calls)
                  main_w += w
                  main_q += q
              in_window_idx.update(range(i, j))
              for first, last, sr in subs:
                  if inside(first):
                      sub_w += working_waiting(first, last, sr, tool_calls(sr))[0]
                      toks += out_tokens(sr)
          # each message id counts once per session, at its first appearance, if that falls in an in-window episode
          seen_ids = set()
          for idx, r in enumerate(ev):
              if r.get("type") != "assistant":
                  continue
              m = r.get("message") or {}
              key = m.get("id") or r.get("requestId")
              if key in seen_ids:
                  continue
              seen_ids.add(key)
              if idx in in_window_idx:
                  toks += (m.get("usage") or {}).get("output_tokens", 0) or 0
    split = res["agent_hours_split"]
    checks = [("n.prompts", prompts, res["n"]["prompts"], 0),
              ("window.active_days", len(days), res["window"]["active_days"], 0),
              ("main working h", round(main_w / 3600, 2), split["main"]["working"], 0.011),
              ("main waiting_jobs h", round(main_q / 3600, 2), split["main"]["waiting_jobs"], 0.011),
              ("subagent working h", round(sub_w / 3600, 2), split["subagents"]["working"], 0.011),
              ("output_tokens_total", toks, res["output_tokens_total"], 0)]
    ok = True
    for name, mine, kit, tol in checks:
        good = abs(mine - kit) <= tol
        ok &= good
        print(f"verify: {name:22} independent={mine:<12} result.json={kit:<12} {'OK' if good else 'MISMATCH'}")
    print("verify: PASS" if ok else "verify: FAIL — report this to the organisers; do not edit anything")
    if not ok:
        raise SystemExit(1)


def privacy_check(args):
    """result.json may contain only numbers, booleans, nulls, dates and a fixed set of identifier strings."""
    r = json.load(open(os.path.join(HERE, "result.json")))
    ident = {"kit_version", "study_id", "judge_model", "judge_effort", "config_sha256", "run_id", "tz"}
    bad = []

    def walk(x, path, key):
        if isinstance(x, dict):
            for k, v in x.items():
                if not re.fullmatch(r"[A-Za-z0-9_>\-]+", str(k)):
                    bad.append((path, "key", k))
                walk(v, f"{path}.{k}", k)
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, f"{path}[{i}]", key)
        elif isinstance(x, str):
            if not (key in ident and re.fullmatch(r"[A-Za-z0-9._\-]{1,64}", x)
                    or re.fullmatch(r"\d{4}-\d{2}-\d{2}", x) or x in PHASES):
                bad.append((path, "value", x[:40]))
        elif not (x is None or isinstance(x, (bool, int, float))):
            bad.append((path, "type", type(x).__name__))

    walk(r, "result", None)
    if bad:
        for b in bad:
            print("privacy-check: unexpected", b)
        raise SystemExit("privacy-check: FAIL — do not upload; report this to the organisers")
    print(f"privacy-check: PASS — {len(json.dumps(r))} bytes; only numbers, dates, phase names and "
          f"version/config identifiers")


def dashboard(args):
    """Render dashboard.html from result.json and dashboard_template.html (no other inputs)."""
    r = json.load(open(os.path.join(HERE, "result.json")))
    tpl = open(os.path.join(HERE, "dashboard_template.html")).read()
    assert "__RESULT_JSON__" in tpl, "dashboard_template.html is missing the __RESULT_JSON__ placeholder"
    out = os.path.join(HERE, "dashboard.html")
    open(out, "w").write(tpl.replace("__RESULT_JSON__", json.dumps(r)))
    print(f"dashboard: wrote {out}")


# ---------------------------------------------------------------- validate (optional, volunteers)

VALIDATION_OPTIONS = [
    {"level": 2, "label": "I led, Claude assisted",
     "description": "I did the work/thinking; Claude answered questions, explained, or made small edits (AL1–2)"},
    {"level": 3, "label": "Close collaboration",
     "description": "Claude did big chunks, but I directed closely and diagnosed/fixed problems (AL3)"},
    {"level": 4, "label": "Claude led",
     "description": "Claude did most of it end-to-end from a high-level ask; I mostly supervised (AL4)"},
    {"level": 5, "label": "Claude autonomous",
     "description": "No involvement from me beyond kicking it off (AL5)"},
]


def validate(args):
    V = CFG["validation"]
    tasks = [t for t in jl(os.path.join(WORK, "tasks_local.jsonl")) if t["prompts"] >= V["min_prompts_per_task"]]
    if not args.answers:
        rng, n = random.Random(V["seed"]), V["n_tasks"]
        led, notled = [t for t in tasks if t["al"] >= 4], [t for t in tasks if t["al"] < 4]
        pick = rng.sample(led, min(len(led), n // 2)) + rng.sample(notled, min(len(notled), n - n // 2))
        rng.shuffle(pick)
        sheet = [dict(task_id=t["task_id"], when=t["start"][:10], title=t["title"],
                      first_prompt=clip(t["first_prompt"], 300)) for t in pick]
        json.dump(dict(question="How did this task go?", options=VALIDATION_OPTIONS, tasks=sheet),
                  open(os.path.join(WORK, "validation_sheet.json"), "w"), indent=1)
        print(f"wrote work/validation_sheet.json with {len(sheet)} tasks (judge labels hidden)")
        return
    ans = json.load(open(args.answers))  # {"T0012": 3, ...}; values are option levels 2-5, skipped tasks omitted
    lab = {t["task_id"]: t["al"] for t in tasks}
    # AL1 and AL2 share one option, so the judge's AL1 is compared as 2
    rows = [(max(lab[k], 2), int(v)) for k, v in ans.items() if k in lab]
    if any(h not in (2, 3, 4, 5) for _, h in rows):
        raise SystemExit("validate: answers must be 2, 3, 4 or 5 (the option levels)")
    n = len(rows)
    if not n:
        raise SystemExit("validate: no answers to score")
    val = dict(n=n,
               al_exact=round(sum(j == h for j, h in rows) / n, 3),
               al_within_one=round(sum(abs(j - h) <= 1 for j, h in rows) / n, 3),
               al4plus_agreement=round(sum((j >= 4) == (h >= 4) for j, h in rows) / n, 3),
               mean_judge_minus_owner=round(sum(j - h for j, h in rows) / n, 2),
               judge_higher=sum(j > h for j, h in rows), judge_lower=sum(j < h for j, h in rows),
               confusion_judge_to_owner={f"{j}->{h}": c for (j, h), c in sorted(collections.Counter(rows).items())})
    out = os.path.join(HERE, "result.json")
    r = json.load(open(out))
    r["validation"] = val
    json.dump(r, open(out, "w"), indent=1)
    print("validation:", val)
    dashboard(args)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "preflight", "extract", "judge"):
        sub.add_parser(name)
    sub.add_parser("aggregate")
    sub.add_parser("dashboard")
    sub.add_parser("verify")
    sub.add_parser("privacy-check")
    p = sub.add_parser("validate"); p.add_argument("--answers")
    args = ap.parse_args()
    if args.cmd in ("run", "preflight"):
        preflight(args)
    if args.cmd in ("run", "extract"):
        extract(args)
    if args.cmd in ("run", "judge"):
        judge(args)
    if args.cmd in ("run", "aggregate"):
        aggregate(args)
    if args.cmd in ("run", "aggregate", "dashboard"):
        dashboard(args)
    if args.cmd == "verify":
        verify(args)
    if args.cmd == "privacy-check":
        privacy_check(args)
    if args.cmd == "validate":
        validate(args)


if __name__ == "__main__":
    main()
