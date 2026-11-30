#!/usr/bin/env python3
"""Convert Claude Tag (Claude in Slack) session events into Claude Code-shaped transcripts, so every kit script reads
them unchanged. PROTOTYPE: written from the field names a Claude Tag session reported (2026-11-25), not yet run on
real pages; the first real run should check `stats` below against the sessions' own result events.

  python3 tag_adapter.py <pages_dir> <out_projects_dir>
  python3 tag_adapter.py --census <pages_dir>            # counts only, writes nothing

Where the pages come from. A Claude Tag session reads another session with its `list_events` tool, 100 events a
page. A page too large for the conversation is saved by the harness under ~/.claude/projects/.../tool-results/ and the
model sees only a preview; that saved file is a page. This is how the harness handles large tool results, not a
documented export, so it can change.

<pages_dir> holds one folder per session, named by its session id, with that session's page files in it (any names):

  <pages_dir>/<session id>/*            each: some wrapper text around {"ccr": {"data": [...], "has_more", "first_id", "last_id"}}

<out_projects_dir> gets the layout Claude Code uses:

  <out>/tag-workspace/<session id>.jsonl                               one Claude Tag thread = one session
  <out>/tag-workspace/<session id>/subagents/agent-<tool use id>.jsonl  events of each helper agent it launched

What maps to what (event -> Claude Code record). An event is {"created_at", "<kind>": {...}}; the kind's fields may sit
beside `uuid` or inside `internal_anthropic_catchall`, so both are read.
  user, text content, no parent_tool_use_id   -> type=user, origin.kind=human; see "The Slack envelope" below
  user, tool_result content                   -> type=user (tool results)
  assistant                                   -> type=assistant, message {id, model, content, usage} as it is
  result                                      -> system turn_duration (durationMs)
  any event with parent_tool_use_id           -> the same, in that helper agent's subagent file
  system, stream_event, tool_progress, others -> dropped

The Slack envelope (structure reported from 69 real prompts, 2026-11-26). The kit counts a prompt as typed only when it
does not start with "<", and in Claude Tag most top-level user texts do:
  <wake ...> ... <thread> <message ... trigger ...>TEXT</message> ... </wake>
      a Slack message woke the session. The prompt becomes TEXT of the message that has the `trigger` attribute; the
      other thread messages, reactions and notes in the envelope are dropped (they may be other people's words).
      A wake with no trigger message is kept whole, so it stays not typed.
  <session-context nonce=...> ... </session-context> REST
      the harness's context block at session start: removed, and REST is read as above.
  <task-notification>, <agent-message from=...>
      a background task finishing, a helper agent reporting: kept whole, not typed, as in local transcripts.
Anyone in the thread can trigger a wake, so a prompt is "typed by a person in the thread", not always by the requester.

A session is refused when every page says has_more=true: the paging did not reach the start, and a partial session
would undercount without saying so. The last page leaves has_more out (seen 2026-11-26), so a page with has_more
missing or false counts as the end. Thinking text is not in the events (only token counts), as in local transcripts.
"""
import argparse
import collections
import datetime as dt
import glob
import html
import json
import os
import re

KEPT = ("user", "assistant", "result")
CWD = "/workspace"


def read_page(path):
    """The {"data", "has_more", "first_id", "last_id"} of one saved list_events page (wrapper text around it is ignored)."""
    text = open(path, errors="replace").read()
    for m in re.finditer(r'\{\s*"ccr"', text):
        try:
            obj, _ = json.JSONDecoder().raw_decode(text, m.start())
        except ValueError:
            continue
        ccr = obj.get("ccr")
        if isinstance(ccr, dict) and isinstance(ccr.get("data"), list):
            return ccr
    return None


def iso(ts):
    """A timestamp as Claude Code writes it. Events carry created_at as text or as epoch seconds / milliseconds."""
    if isinstance(ts, (int, float)):
        return dt.datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return ts if isinstance(ts, str) and ts else None


def unwrap(ev):
    """(kind, fields, timestamp) of one event, or None for a kind that is dropped."""
    for kind in KEPT:
        inner = ev.get(kind)
        if not isinstance(inner, dict):
            continue
        extra = inner.get("internal_anthropic_catchall")
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except ValueError:
                extra = None
        fields = dict(extra if isinstance(extra, dict) else {}, **{k: v for k, v in inner.items() if k != "internal_anthropic_catchall"})
        return kind, fields, iso(fields.get("timestamp")) or iso(ev.get("created_at"))
    return None


def is_tool_result(content):
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


CONTEXT = re.compile(r"\A\s*<session-context\b[^>]*>.*?</session-context>\s*", re.S)
TRIGGER = re.compile(r"<message\b(?=[^>]*\strigger\b)[^>]*>(.*?)</message>", re.S)


def person_text(text):
    """(the prompt as the kit should read it, what it was): the Slack envelope removed where there is one.
    what: "plain", "wake" (a Slack message, unwrapped), "wake_no_trigger" or "other_tag" (kept whole, not typed)."""
    text = CONTEXT.sub("", text, count=1)
    if not text.lstrip().startswith("<"):
        return text, "plain"
    if not text.lstrip().startswith("<wake"):
        return text, "other_tag"
    found = TRIGGER.findall(text)
    said = html.unescape(found[-1]).strip() if found else ""
    return (said, "wake") if said else (text, "wake_no_trigger")


def convert_session(pages, sid):
    """Page files of one session -> ({agent id or None: [records]}, stats). Records are in time order."""
    stats = collections.Counter(pages=0)
    events, seen, complete = [], set(), False
    for p in pages:
        ccr = read_page(p)
        if ccr is None:
            stats["unreadable_pages"] += 1
            continue
        stats["pages"] += 1
        complete = complete or not ccr.get("has_more")   # the last page omits has_more; earlier ones say true
        for ev in ccr["data"]:
            got = unwrap(ev) if isinstance(ev, dict) else None
            if not got:
                stats["dropped_events"] += 1
                continue
            kind, f, ts = got
            uid = f.get("uuid") or f"{kind}-{ts}-{len(events)}"
            if uid in seen or not ts:
                stats["duplicate_events" if uid in seen else "no_timestamp"] += 1
                continue
            seen.add(uid)
            events.append((ts, len(events), kind, uid, f))
    events.sort(key=lambda e: (e[0], e[1]))
    out = collections.defaultdict(list)
    for ts, _, kind, uid, f in events:
        agent = f.get("parent_tool_use_id") or None
        base = dict(uuid=uid, timestamp=ts, sessionId=sid, cwd=CWD, version="claude-tag")
        if agent:
            base["agentId"] = agent
        msg = f.get("message") if isinstance(f.get("message"), dict) else {}
        if kind == "assistant":
            out[agent].append(dict(base, type="assistant", message=dict(msg, role="assistant")))
            stats["assistant"] += 1
        elif kind == "user":
            content = msg.get("content")
            if is_tool_result(content):
                out[agent].append(dict(base, type="user", message=dict(role="user", content=content)))
                stats["tool_results"] += 1
            elif agent:        # a helper agent's instruction: not the person's prompt
                out[agent].append(dict(base, type="user", message=dict(role="user", content=content)))
            else:
                said, what = person_text(text_of(content))
                out[agent].append(dict(base, type="user", origin={"kind": "human"}, message=dict(role="user", content=said)))
                stats["prompts"] += what in ("plain", "wake")              # what the kit will count as typed
                stats["prompts_from_slack"] += what == "wake"
                stats["not_typed"] += what in ("other_tag", "wake_no_trigger")   # notifications, helper reports
                stats["wake_without_trigger"] += what == "wake_no_trigger"
                if what == "wake" and said.startswith("<"):                # a Slack message that itself starts with "<"
                    stats["prompts_starting_with_tag"] += 1
        else:   # result: one per turn
            out[agent].append(dict(base, type="system", subtype="turn_duration", durationMs=f.get("duration_ms") or 0))
            stats["results"] += 1
            stats["reported_cost_usd_x100"] += int(round(100 * (f.get("total_cost_usd") or 0)))
    stats["complete"] = int(complete)
    return out, stats


def convert(pages_dir, out):
    """Every session folder under pages_dir -> transcripts under out. Returns {session id: stats}; a session whose
    paging did not reach its start is not written (stats['complete'] == 0)."""
    report = {}
    for d in sorted(glob.glob(os.path.join(pages_dir, "*", ""))):
        sid = os.path.basename(os.path.normpath(d))
        recs, stats = convert_session(sorted(p for p in glob.glob(os.path.join(d, "*")) if os.path.isfile(p)), sid)
        report[sid] = dict(stats)
        if not stats["complete"] or not recs.get(None):
            continue
        base = os.path.join(out, "tag-workspace")
        for agent, rs in recs.items():
            dest = os.path.join(base, sid + ".jsonl") if agent is None else os.path.join(base, sid, "subagents", f"agent-{agent}.jsonl")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w") as fh:
                for r in rs:
                    fh.write(json.dumps(r) + "\n")
    return report


def incomplete(report):
    return sorted(s for s, st in report.items() if not st.get("complete"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("pages_dir")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--census", action="store_true")
    a = ap.parse_args()
    tmp = None
    if a.census or not a.out:
        import tempfile
        tmp = a.out = tempfile.mkdtemp(prefix="tag-census-")
    rep = convert(a.pages_dir, a.out)
    if tmp:
        import shutil
        shutil.rmtree(tmp)
    for sid, st in rep.items():
        print(sid, st)
    if incomplete(rep):
        print("NOT WRITTEN (paging did not reach the start):", ", ".join(incomplete(rep)))
