#!/usr/bin/env python3
"""Convert Codex rollout logs into Claude Code-shaped transcripts, so every kit script reads them unchanged.

  python3 codex_adapter.py <codex_dir> <out_projects_dir> [--exec skip|session] [--guardian skip|subagent]
  python3 codex_adapter.py --census <codex_dir>          # counts only, writes nothing

<codex_dir> is a Codex sessions tree (~/.codex/sessions, or <participant>/codex in the team mirror), or several joined
with ':' (log_dirs: ~/.codex/sessions and ~/.codex/archived_sessions): any depth of
folders holding rollout-*.jsonl or rollout-*.jsonl.zst (compressed), one file per thread. <out_projects_dir> gets the layout Claude Code uses:

  <out>/codex-<cwd slug>/x<hash>-<thread id>.jsonl                      one interactive Codex thread = one session
  <out>/codex-<cwd slug>/x<hash>-<thread id>/subagents/agent-<id>.jsonl its spawned agents (any depth, attached to the root)

Point CLAUDE_CONFIG_DIR/projects at a folder that holds these directories (or symlinks to them) next to the Claude
Code project directories and run the kit as usual.

What maps to what (Codex record -> Claude Code record the kit already understands):
  user message the person typed          -> type=user, origin.kind=human
      new logs: response_item message role=user whose content kinds are all 'user.text'; a leading
      <in-app-browser-context> block is stripped; <send_user_message_question_reply> is the person answering a question.
      old logs (no content kinds): event_msg user_message.
      Injected AGENTS.md / environment / plugin / open-page blocks are NOT prompts.
  assistant message (commentary, final)  -> type=assistant, text block
  exec / exec_command                    -> tool_use Bash {command}; a run of consecutive `wait` polls -> ONE Bash call, so a
                                            long wait counts as waiting on a job by the kit's own >5 min shell rule
  patch_apply_end (files changed)        -> tool_use Edit {file_path}, one per changed file
  apply_patch, or a patch inside exec    -> tool_use Edit {file_path}, one per file in the patch
  request_user_input(_async)             -> tool_use AskUserQuestion (time waiting on the person)
  spawn_agent                            -> tool_use Agent; update_plan -> TodoWrite; other tools keep their names
  *_call_output                          -> tool_result (is_error is not recorded by Codex: always false)
  token_usage_record (else token_count)  -> usage on an assistant record; cached input -> cache_read_input_tokens.
                                            output_tokens includes reasoning tokens, as Claude Code's does; the reasoning
                                            part is also kept on its own (output_tokens_details.thinking_tokens).
  turn_context effort                    -> effort on that usage record (the reasoning effort the turn ran at)
  thread_settings_applied service_tier   -> usage.speed on the usage records after it, in Claude Code's words: default ->
                                            standard, priority (Fast mode; Codex stores "fast" as "priority") -> fast,
                                            ultrafast as it is, any other tier as Codex names it (shared as "other").
                                            Logs without the event give no speed ("none"). It is the tier asked for,
                                            not the one served. Values from Codex's source (config_types.rs,
                                            2026-12-13); only "default" was seen in real logs.
  task_complete / turn_aborted           -> system turn_duration (durationMs); an abort also writes the
                                            '[Request interrupted by user]' marker the kit counts as an interrupt
  session_meta source.subagent           -> a subagent transcript of its root thread

Not carried over: tool errors, background-task notifications (Codex has none), compaction replays (not re-emitted, so
nothing to dedupe). Cost comes from the OpenAI rows of study_config.json's price table.

Session kinds. 'exec' threads are non-interactive `codex exec` runs started by a script or by another agent, not by a
person typing; with --exec skip (default) they are left out and counted in the census, with --exec session each
becomes a session whose prompt counts as a human prompt. 'guardian' threads are Codex's automatic approval reviewers
(seconds each): skipped by default.

When ccusage.py runs this (CCUSAGE_CODEX_DIR), guardian threads stay out (they review approval requests and do no work
of their own; their threads idle for most of their life, so timing them would invent agent hours), and exec runs are
handled by ccusage.link_codex_exec: attached to the Claude Code agent that launched them, or kept as sessions started by
a script. CCUSAGE_LEGACY_EPISODES=1 restores the defaults above for exec runs.
"""
import argparse, collections, glob, hashlib, io, json, os, re, subprocess, sys

SPEED_OF_TIER = {"default": "standard", "fast": "fast", "priority": "fast"}   # Codex service tier -> usage.speed (2026-12-13)
TOOL_NAME = {"exec": "Bash", "exec_command": "Bash", "wait": "Bash", "sleep": "Bash", "write_stdin": "Bash", "apply_patch": "Edit",
             "request_user_input": "AskUserQuestion", "request_user_input_async": "AskUserQuestion",
             "spawn_agent": "Agent", "update_plan": "TodoWrite"}
PATCH_FILE = re.compile(r"\*\*\* (?:Update|Add|Delete) File: ([^\\\n\"'`]+)")   # also inside a JS string, where newlines are escaped
BROWSER_CTX = re.compile(r"^\s*<in-app-browser-context\b.*?</in-app-browser-context>\s*", re.S)
REPLY = re.compile(r"^\s*<send_user_message_question_reply>(.*?)</send_user_message_question_reply>\s*$", re.S)


UNREADABLE = set()   # compressed logs this machine could not unpack: counted in the stats and census, never silent


def open_log(path):
    """A Codex log as text. Codex compresses older logs to rollout-*.jsonl.zst (seen from 2026-11-09; until 2026-12-04
    the kit read only .jsonl and skipped them without a word). Unpacked with Python 3.14's compression.zstd, else the
    zstandard package, else the zstd command; None when none of them is there."""
    if not path.endswith(".zst"):
        return open(path, errors="replace")
    try:
        from compression import zstd
        return zstd.open(path, "rt", errors="replace")
    except ImportError:
        pass
    try:
        import zstandard
        return io.TextIOWrapper(zstandard.ZstdDecompressor().stream_reader(open(path, "rb"), closefd=True), errors="replace")
    except ImportError:
        pass
    try:
        out = subprocess.run(["zstd", "-dcq", path], capture_output=True, check=True).stdout
        return io.StringIO(out.decode(errors="replace"))
    except (OSError, subprocess.CalledProcessError):
        return None


def lines(path):
    fh = open_log(path)
    if fh is None:
        if not UNREADABLE:   # once; the count is in the stats and the census
            print(f"codex: cannot unpack compressed logs such as {path}: install the zstd command or the zstandard "
                  "package, or use Python 3.14+", file=sys.stderr)
        UNREADABLE.add(path)
        return
    with fh:
        for l in fh:
            try:
                o = json.loads(l)
            except ValueError:
                continue
            if isinstance(o, dict):
                yield o


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and isinstance(b.get("text"), str))


def meta_of(path):
    """Thread id, kind (interactive | exec | guardian | subagent), parent thread, cwd, version, start time."""
    for o in lines(path):
        if o.get("type") != "session_meta":
            continue
        p = o.get("payload") or {}
        src = p.get("source")
        parent = p.get("parent_thread_id")
        if isinstance(src, dict):
            sub = src.get("subagent")
            if isinstance(sub, dict):
                for v in sub.values():
                    if isinstance(v, dict) and v.get("parent_thread_id"):
                        parent = parent or v["parent_thread_id"]
            kind = "guardian" if p.get("thread_source") == "guardian_review" or sub == {"other": "guardian"} else "subagent"
        else:
            kind = "exec" if src == "exec" else "interactive"
        return dict(id=p.get("id"), kind=kind, parent=parent, cwd=p.get("cwd") or "", version=p.get("cli_version"),
                    originator=p.get("originator"), ts=o.get("timestamp"), path=path)
    return None


def human_text(o, p, old_style):
    """The typed prompt in this user message, or None when the message was injected by Codex."""
    if old_style:
        return None                                  # old logs: prompts come from event_msg user_message instead
    kinds = (p.get("internal_chat_message_metadata_passthrough") or {}).get("content_item_kinds") or []
    if "user.text" not in kinds or any(k not in ("user.text", "user.image") for k in kinds):   # an image may come with it (2026-11-26)
        return None
    txt = BROWSER_CTX.sub("", text_of(p.get("content")))
    m = REPLY.match(txt)
    if m:
        txt = m.group(1)
    txt = txt.strip()
    if txt and "user.image" in kinds:
        txt += "\n" + IMAGE_NOTE
    return txt if txt and not txt.startswith("<") else None


def tool_input(name, raw):
    try:
        a = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        a = None
    if name in ("exec", "exec_command"):
        cmd = a.get("cmd") if isinstance(a, dict) and a.get("cmd") else raw if isinstance(raw, str) else ""
        # newer Codex runs everything through `exec` code cells; a cell that applies a patch names the files it edits
        return [{"command": cmd}] + [{"file_path": f.strip()} for f in dict.fromkeys(PATCH_FILE.findall(cmd))]
    if name in ("wait", "sleep", "write_stdin"):
        return [{"command": name}]
    if name == "apply_patch":
        files = PATCH_FILE.findall(raw if isinstance(raw, str) else "") or [""]
        return [{"file_path": f.strip()} for f in files]
    if name == "spawn_agent":   # the instruction is kept: in the sub-agent's own log it is encrypted (2026-11-26)
        a = a if isinstance(a, dict) else {}
        msg = a.get("message", "")
        return [{"description": a.get("task_name", ""), "prompt": ENCRYPTED_NOTE if is_cipher(msg) else msg}]
    return [a if isinstance(a, dict) else {}]


IMAGE_NOTE = "[an image was attached here; it is not shown]"
ENCRYPTED_NOTE = "[the instruction is encrypted in the Codex logs; its text is not available]"


def is_cipher(s):
    """Encrypted text: a long run with no whitespace (Codex encrypts sub-agent instructions in both logs, 2026-11-26)."""
    return isinstance(s, str) and len(s) > 80 and not re.search(r"\s", s)
PATH_OF = {}      # thread id -> rollout file (filled by scan)
_SPAWNS = {}
FORK_NOTE = ("This sub-agent was forked: it started with a copy of its launcher's conversation up to this point. "
             "That copy is left out here; it is in the launcher's own transcript.")


def spawn_messages(parent_id):
    """task name -> [(timestamp, instruction)] for the spawn_agent calls in a thread's own log."""
    if parent_id not in _SPAWNS:
        out = collections.defaultdict(list)
        p = PATH_OF.get(parent_id)
        for o in lines(p) if p and os.path.exists(p) else []:
            pl = o.get("payload") if isinstance(o.get("payload"), dict) else {}
            if o.get("type") == "response_item" and pl.get("name") == "spawn_agent":
                raw = pl.get("arguments") if pl.get("type") == "function_call" else pl.get("input")
                try:
                    a = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    continue
                if isinstance(a, dict) and a.get("task_name"):
                    out[a["task_name"]].append((o.get("timestamp") or "", a.get("message") or ""))
        _SPAWNS[parent_id] = out
    return _SPAWNS[parent_id]


def agent_message(p):
    """A multi-agent message: (type, task path, sender, payload text) from its plain-text header; the payload is ''
    when it is encrypted."""
    head = "\n".join(x.get("text", "") for x in p.get("content") or [] if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text"))
    field = lambda k: (re.search(rf"^{k}:[ \t]*(.*)$", head, re.M) or [None, ""])[1].strip()
    m = re.search(r"^Payload:[ \t]*\n?(.*)\Z", head, re.M | re.S)
    payload = m.group(1).strip() if m else ""
    if is_cipher(payload):   # ciphertext, not text (2026-11-26)
        payload = ""
    return field("Message Type"), field("Task name"), field("Sender"), payload


def _thread_spawn(meta):
    """The thread_spawn part of a sub-agent's session_meta source ({} otherwise; source can be a plain string)."""
    src = meta.get("source")
    sub = src.get("subagent") if isinstance(src, dict) else None
    ts = sub.get("thread_spawn") if isinstance(sub, dict) else None
    return ts if isinstance(ts, dict) else {}


def fork_start(recs, meta):
    """In a forked sub-agent's log, the index of its own first record: the message giving it its task (recipient = its
    agent path). Everything before is a copy of the parent's log, written at fork time (checked on all 66 forks in the
    team's logs, 2026-11-26). 0 if not a fork or no such message."""
    if not meta.get("forked_from_id"):
        return 0
    path = meta.get("agent_path") or _thread_spawn(meta).get("agent_path")
    for i, o in enumerate(recs):
        p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
        if o.get("type") == "response_item" and p.get("type") == "agent_message" and path and p.get("recipient") == path:
            return i
    return 0


def convert_thread(path, sid, human_prompts=True):
    """One rollout file -> a list of Claude Code-shaped records. sid = the session these records belong to."""
    recs = list(lines(path))
    old_style = any(o.get("type") == "event_msg" and (o.get("payload") or {}).get("type") == "user_message" for o in recs)
    has_usage_rec = any(o.get("type") == "token_usage_record" for o in recs)
    out, model, cwd, version, n, last_total, effort = [], None, "", None, 0, None, None
    speed = None   # the thread's service tier, as a usage.speed value (SPEED_OF_TIER)
    tid = None
    meta = next(((o.get("payload") or {}) for o in recs if o.get("type") == "session_meta"), {})
    start = fork_start(recs, meta)          # forks: the parent's copied records are skipped (2026-11-26)
    me = meta.get("agent_path") or _thread_spawn(meta).get("agent_path")
    parent = meta.get("parent_thread_id") or _thread_spawn(meta).get("parent_thread_id")
    me = me or (None if parent else "/root")   # the root thread's path in multi-agent messages
    call_name = {}                          # call id -> Codex tool name
    spawn_call = {}                         # task name -> this thread's spawn_agent call id (for the sub-agent's final report)

    def emit(o, typ, **kw):
        nonlocal n
        n += 1
        kw.pop("_synthetic", None)
        r = dict(type=typ, uuid=f"codex-{tid}-{n}", timestamp=o.get("timestamp"), sessionId=sid, cwd=cwd, version=f"codex-{version}")
        r.update(kw)
        out.append(r)

    for i, o in enumerate(recs):
        t, p = o.get("type"), o.get("payload") if isinstance(o.get("payload"), dict) else {}
        pt = p.get("type")
        if not o.get("timestamp"):
            continue
        if i < start and t not in ("session_meta", "turn_context") and pt != "thread_settings_applied":
            continue
        if t == "response_item" and pt == "agent_message":
            kind, task, sender, payload = agent_message(p)
            if kind == "NEW_TASK" and me and p.get("recipient") == me:   # this sub-agent's instruction, from its launcher's log
                ms = sorted((x for x in spawn_messages(parent).get(me.rsplit("/", 1)[-1], []) if x[0] <= o["timestamp"]), key=lambda x: x[0])
                found = ms[-1][1] if ms else ""
                text = payload or (found if found and not is_cipher(found) else "") or ENCRYPTED_NOTE
                emit(o, "user", isMeta=True, origin={"kind": "peer"},
                     message=dict(role="user", content=(FORK_NOTE + "\n\n" if start else "") + f"INSTRUCTION FROM {sender or 'THE LAUNCHING AGENT'}:\n{text}"))
            elif kind == "FINAL_ANSWER" and payload and p.get("author") != me:   # a sub-agent's report arriving: the result of the call that launched it
                cid = spawn_call.get((sender or task).rsplit("/", 1)[-1])   # the sender is the sub-agent; "Task name" is the receiver
                if cid:
                    emit(o, "user", message=dict(role="user", content=[{"type": "tool_result", "tool_use_id": cid, "content": payload, "is_error": False}]))
                else:
                    emit(o, "user", isMeta=True, origin={"kind": "peer"}, message=dict(role="user", content=f"FINAL REPORT FROM {sender or task}:\n{payload}"))
            elif kind and p.get("recipient") == me:
                emit(o, "user", isMeta=True, origin={"kind": "peer"}, message=dict(role="user", content=(
                    f"MESSAGE FROM {sender or 'ANOTHER AGENT'} ({kind.lower()}):\n{payload}" if payload else
                    f"[a message from {sender or 'another agent'} ({kind.lower()}) arrived here; its text is encrypted in this log (the sender's message tool call holds it)]")))
            continue
        if t == "session_meta":
            tid, cwd, version = tid or p.get("id"), p.get("cwd") or cwd, p.get("cli_version") or version
        elif t == "turn_context":
            model, cwd, effort = p.get("model") or model, p.get("cwd") or cwd, p.get("effort") or effort
        elif t == "event_msg" and pt == "thread_settings_applied":
            tier = (p.get("thread_settings") or {}).get("service_tier")
            speed = SPEED_OF_TIER.get(tier, tier) if isinstance(tier, str) else speed
        elif t == "response_item" and pt == "message":
            if p.get("role") == "assistant":
                emit(o, "assistant", message=dict(role="assistant", model=model, content=[{"type": "text", "text": text_of(p.get("content"))}]))
            elif p.get("role") == "user":
                h = human_text(o, p, old_style) if human_prompts else None
                if h is not None:
                    emit(o, "user", origin={"kind": "human"}, message=dict(role="user", content=h))
                else:                                     # injected context: kept as a meta record (never a prompt)
                    emit(o, "user", isMeta=True, message=dict(role="user", content=text_of(p.get("content"))))
        elif t == "event_msg" and pt == "user_message" and old_style and human_prompts:
            txt = (p.get("message") or "").strip()
            if txt and not txt.startswith("<"):
                emit(o, "user", origin={"kind": "human"}, _synthetic=True, message=dict(role="user", content=txt))
        elif t == "response_item" and pt in ("function_call", "custom_tool_call"):
            name = p.get("name") or ""
            call_name[p.get("call_id")] = name
            if name == "spawn_agent":
                a = tool_input(name, p.get("arguments") if pt == "function_call" else p.get("input"))[0]
                if a.get("description"):
                    spawn_call[a["description"]] = p.get("call_id")
            blocks = [{"type": "tool_use", "id": f"{p.get('call_id')}#{i}" if i else p.get("call_id"), "name": "Edit" if "file_path" in inp and len(inp) == 1 else TOOL_NAME.get(name, name), "input": inp}
                      for i, inp in enumerate(tool_input(name, p.get("arguments") if pt == "function_call" else p.get("input")))]
            emit(o, "assistant", message=dict(role="assistant", model=model, content=blocks))
        elif t == "response_item" and pt in ("function_call_output", "custom_tool_call_output"):
            out_text = text_of(p.get("output"))
            if call_name.get(p.get("call_id")) == "request_user_input_async" and out_text.strip() == '{"accepted":true}':
                out_text = "[the question was delivered to the person; this is not their answer, which (if any) comes later as their message]"
            emit(o, "user", message=dict(role="user", content=[{"type": "tool_result", "tool_use_id": p.get("call_id"),
                                                                 "content": out_text, "is_error": False}]))
        elif t == "token_usage_record" or (t == "event_msg" and pt == "token_count" and not has_usage_rec):
            if t == "token_usage_record":
                u, mid = p.get("usage") or {}, p.get("response_id")
            else:
                info = p.get("info") or {}
                total = json.dumps(info.get("total_token_usage"), sort_keys=True)
                if not info or total == last_total:        # token_count repeats when nothing new was generated
                    continue
                last_total, u, mid = total, info.get("last_token_usage") or {}, None
            cached = u.get("cached_input_tokens", 0) or 0
            usage = dict(input_tokens=max((u.get("input_tokens", 0) or 0) - cached, 0), cache_read_input_tokens=cached,
                         cache_creation_input_tokens=u.get("cache_write_input_tokens", 0) or 0, output_tokens=u.get("output_tokens", 0) or 0)
            if u.get("reasoning_output_tokens"):         # a part of output_tokens, not on top of it (2026-11-27)
                usage["output_tokens_details"] = dict(thinking_tokens=u["reasoning_output_tokens"])
            if speed:
                usage["speed"] = speed
            emit(o, "assistant", message=dict(role="assistant", id=mid or f"codex-usage-{tid}-{n}", model=model, content=[], usage=usage),
                 **({"effort": effort} if isinstance(effort, str) else {}))
        elif t == "event_msg" and pt == "patch_apply_end" and isinstance(p.get("changes"), dict) and p.get("success", True):
            cid = f"{p.get('call_id')}-patch"            # files changed by a patch (most Codex edits go through exec, not apply_patch)
            emit(o, "assistant", message=dict(role="assistant", model=model, content=[
                {"type": "tool_use", "id": f"{cid}#{i}", "name": "Edit", "input": {"file_path": f}} for i, f in enumerate(p["changes"])]))
            emit(o, "user", message=dict(role="user", content=[
                {"type": "tool_result", "tool_use_id": f"{cid}#{i}", "content": "", "is_error": False} for i, _ in enumerate(p["changes"])]))
        elif t == "event_msg" and pt in ("task_complete", "turn_aborted"):
            emit(o, "system", subtype="turn_duration", durationMs=p.get("duration_ms") or 0)
            if pt == "turn_aborted":
                nxt = next(((x.get("payload") or {}) for x in recs[i + 1:] if (x.get("payload") or {}).get("type") == "task_started"), {})
                if (nxt.get("turn_attribution") or {}).get("turn_trigger") == "daemon_recovery":   # the Codex server restarted (2026-11-26)
                    emit(o, "user", isMeta=True, message=dict(role="user", content="[the turn was aborted because the Codex server restarted; not the person]"))
                else:
                    emit(o, "user", _synthetic=True, message=dict(role="user", content="[Request interrupted by user]"))
    return merge_waits(out)


def merge_waits(out):
    """Codex polls a running command with repeated short `wait` calls. A run of consecutive waits (no other tool call,
    prompt or turn end between them) becomes ONE Bash call from the first poll to the last result, so the kit's
    'shell call longer than 5 minutes = waiting on a job' rule sees the whole wait."""
    is_wait = lambda b: b.get("type") == "tool_use" and b.get("name") == "Bash" and (b.get("input") or {}).get("command") == "wait"
    drop, chain, wait_ids, last_res = set(), None, set(), None
    for i, r in enumerate(out):
        c = (r.get("message") or {}).get("content")
        blocks = c if isinstance(c, list) else []
        if r["type"] == "assistant" and any(is_wait(b) for b in blocks):
            wait_ids.add(blocks[0]["id"])
            if chain is None:
                chain = blocks[0]["id"]
            else:
                drop.add(i)
                if last_res is not None:
                    drop.add(last_res)
            last_res = None
        elif r["type"] == "user" and blocks and blocks[0].get("type") == "tool_result" and blocks[0].get("tool_use_id") in wait_ids:
            if chain is not None:
                blocks[0]["tool_use_id"] = chain
                last_res = i
        elif (r["type"] == "assistant" and any(b.get("type") == "tool_use" for b in blocks)) or r["type"] == "system" \
                or (r.get("origin") or {}).get("kind") == "human":
            chain, last_res = None, None
    return [r for i, r in enumerate(out) if i not in drop]


def session_id(thread_id):
    """The Claude Code-side session id of a Codex thread. Starts with 'x' so Codex sessions sort after every Claude Code
    session (hex uuids): adding Codex to a person who is already judged leaves the existing chunk ids untouched. The next
    seven characters are a hash, because the kit builds episode ids from the first eight characters of the session id
    and Codex thread ids (time-ordered uuids) share their first eight characters when started within a minute."""
    return "x" + hashlib.sha1(thread_id.encode()).hexdigest()[:7] + "-" + thread_id


def slug(cwd):
    return "codex-" + (re.sub(r"[^A-Za-z0-9]+", "-", cwd).strip("-") or "unknown")


def log_dirs():
    """This machine's Codex log folders, as one <codex_dir> value ("" without any): sessions, and archived_sessions, where
    Codex moves a chat when it is archived (until 2026-12-23 only sessions was read, so archived chats were missed)."""
    home = os.path.abspath(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"))
    return os.pathsep.join(d for d in (os.path.join(home, n) for n in ("sessions", "archived_sessions")) if os.path.isdir(d))


def is_archived(path):
    return "archived_sessions" in path.split(os.sep)


def archived_sessions():
    """The session ids (session_id) of the archived chats among the threads scanned in this process."""
    return {session_id(t) for t, p in PATH_OF.items() if is_archived(p)}


def split_dirs(codex_dir):
    """The folders of a <codex_dir> value: one folder, or several joined with os.pathsep."""
    return [codex_dir] if os.path.isdir(codex_dir) else [d for d in codex_dir.split(os.pathsep) if d]


def scan(codex_dir):
    files = [f for d in split_dirs(codex_dir)   # in the order given: a chat in both folders is read from sessions
             for f in sorted(glob.glob(os.path.join(d, "**", "*.jsonl"), recursive=True)
                             + glob.glob(os.path.join(d, "**", "*.jsonl.zst"), recursive=True))]
    by_id = {}
    for m in (meta_of(f) for f in files):   # sorted: x.jsonl before x.jsonl.zst, so a thread caught mid-compression counts once
        if m and m["id"] and m["id"] not in by_id:
            by_id[m["id"]] = m
    metas = list(by_id.values())
    PATH_OF.update({m["id"]: m["path"] for m in metas})   # for sub-agent instructions held in the parent's log

    def root(m, depth=0):
        par = by_id.get(m["parent"]) if m["parent"] else None
        return m if par is None or depth > 20 else root(par, depth + 1)
    for m in metas:
        m["root"] = root(m)["id"] if m["kind"] in ("subagent", "guardian") else m["id"]
        m["orphan"] = m["kind"] in ("subagent", "guardian") and m["root"] == m["id"]
    return metas


def convert(codex_dir, out, exec_mode="skip", guardian="skip"):
    metas = scan(codex_dir)
    by_id = {m["id"]: m for m in metas}
    stats = collections.Counter()
    stats["compressed_read"] = sum(m["path"].endswith(".zst") for m in metas)
    stats["archived_read"] = sum(is_archived(m["path"]) for m in metas)
    for m in metas:
        stats[m["kind"]] += 1
        if m["kind"] == "guardian" and guardian == "skip" or m["orphan"]:
            stats["skipped_" + ("orphan" if m["orphan"] else "guardian")] += 1
            continue
        rootm = by_id[m["root"]]
        if rootm["kind"] == "exec" and exec_mode == "skip":
            stats["skipped_exec" + ("" if m is rootm else "_subagent")] += 1
            continue
        d = os.path.join(out, slug(rootm["cwd"]))
        sid = session_id(rootm["id"])
        if m is rootm:
            dest, recs = os.path.join(d, sid + ".jsonl"), convert_thread(m["path"], sid)
            if not any(r["type"] == "user" and (r.get("origin") or {}).get("kind") == "human" for r in recs):
                stats["no_human_prompt"] += 1
        else:
            dest, recs = os.path.join(d, sid, "subagents", f"agent-{m['id']}.jsonl"), convert_thread(m["path"], sid, human_prompts=False)
            for r in recs:   # Codex records who spawned each thread; keep it so the extractor can link parents
                r["agentId"], r["codexParentThread"], r["codexKind"] = m["id"], m["parent"], m["kind"]
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w") as fh:
            for r in recs:
                fh.write(json.dumps(r) + "\n")
        stats["written_" + ("session" if m is rootm else "subagent")] += 1
        stats["records"] += len(recs)
    if UNREADABLE:
        stats["compressed_unreadable"] = len(UNREADABLE)
    return dict(stats)


def census(codex_dir):
    metas = scan(codex_dir)
    c = collections.Counter((m["kind"], (m["ts"] or "")[:7]) for m in metas)
    for (k, mth), n in sorted(c.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        print(f"{mth}  {k:12s} {n}")
    print("threads", len(metas), dict(collections.Counter(m["kind"] for m in metas)), "orphan subagents", sum(m["orphan"] for m in metas))
    print("compressed (.jsonl.zst) read", sum(m["path"].endswith(".zst") for m in metas), "unreadable", len(UNREADABLE))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("codex_dir"); ap.add_argument("out", nargs="?")
    ap.add_argument("--census", action="store_true"); ap.add_argument("--exec", dest="exec_mode", choices=["skip", "session"], default="skip")
    ap.add_argument("--guardian", choices=["skip", "subagent"], default="skip")
    a = ap.parse_args()
    if a.census or not a.out:
        census(a.codex_dir)
    else:
        print(json.dumps(convert(a.codex_dir, a.out, a.exec_mode, a.guardian)))
