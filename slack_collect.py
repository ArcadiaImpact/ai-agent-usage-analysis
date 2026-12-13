#!/usr/bin/env python3
"""Collect the participant's Slack threads with Claude from this Claude Code session's own transcript.
PROTOTYPE: the Slack connector's result format is not documented; this reads what it can and keeps what it cannot
parse as raw text, so the first real run shows what needs adjusting (see `unparsed` in the counts).

Why from the transcript. Only the model can call the Slack connector, and every tool result it gets is recorded word
for word in the session's transcript (~/.claude/projects/<project>/<session id>.jsonl). Copying the results from
there keeps the model from retyping people's messages (slow, costly, and it could change them).

  python3 slack_collect.py <out_dir> --me U0123ABC [--claude U0456DEF] [--days 30] [--until YYYY-MM-DD] [--transcript FILE]

<out_dir> gets:
  threads/<channel>-<thread ts>.json   one thread: {"channel", "thread_ts", "started_by_me", "messages": [...]}
                                       a message: {"ts", "user", "bot", "text"} in time order
  raw/<n>.txt                          a Slack result that could not be read as messages, as it came (if any)
  index.json                           counts per thread and in total; no message text

What is kept:
  - threads whose first message is by --me (the participant started it); others are dropped
  - with --claude: only threads where that Slack user posted or was mentioned
  - threads whose first message is inside the window (--days, ending now or at --until)
  - not direct messages (channel ids starting with D)
  - only results of reading a thread; search results and profile lookups are never copied
  - people's Slack ids, not their names or email addresses
  - other people's messages keep their place in the thread but not their content: the text of a message by anyone
    other than the participant and Claude (or another bot) is replaced with "[redacted: message from someone else]"
    and its author with "other-1", "other-2", ... (numbered per thread). A Slack result that could not be read as
    messages is then not copied at all, since it cannot be redacted.
    other_people=True (skill_config.json "slack_other_people": true) keeps their text and Slack ids instead.
Text that looks like a key or token is replaced (pipeline.scrub).
"""
import argparse
import collections
import glob
import json
import os
import re
import time

SOMEONE_ELSE = "[redacted: message from someone else]"
SAVED = re.compile(r"(/[^\s\"'<>]*tool-results/[^\s\"'<>]+)")


def transcript_path(sid=None):
    """This session's transcript: named by CLAUDE_CODE_SESSION_ID under ~/.claude/projects."""
    sid = sid or os.environ.get("CLAUDE_CODE_SESSION_ID")
    hits = glob.glob(os.path.join(os.path.expanduser("~/.claude/projects"), "*", f"{sid}.jsonl")) if sid else []
    return max(hits, key=os.path.getmtime) if hits else None


def helper_records(transcript):
    """The records of the helpers (sub-agents) this session started: <session>/subagents/**/*.jsonl beside its own
    record. The skill has a small helper read Slack, so the thread text is in the helper's record, not in the main
    conversation, where the participant would pay to re-read it on every later turn (2026-11-27)."""
    base = transcript[:-6] if transcript.endswith(".jsonl") else transcript
    return sorted(glob.glob(os.path.join(base, "subagents", "**", "*.jsonl"), recursive=True))


RESULT = re.compile(r"^### Result \d+ of \d+[ \t]*$", re.M)
HIT_CHANNEL = re.compile(r"^Channel: .*\(ID: ([A-Z][A-Z0-9]+)\)[ \t]*$", re.M)
HIT_TS = re.compile(r"^Message_ts: (\d+\.\d+)[ \t]*$", re.M)
HIT_ROOT = re.compile(r"[?&]thread_ts=(\d+\.\d+)")


def search_hits(text, claude=None):
    """{(channel, thread root)} for the messages a Slack search returned (the connector's "### Result 1 of 6" blocks:
    Channel: #name (ID: C…), Message_ts: …, and a permalink that carries thread_ts when the message is a reply).
    Direct messages are left out: they are never read. With claude (its Slack id) only messages that mention it count:
    a keyword search also returns messages that merely say "Claude"."""
    out = set()
    for part in RESULT.split(text)[1:]:
        c, t = HIT_CHANNEL.search(part), HIT_TS.search(part)
        if c and t and not c.group(1).startswith("D") and (not claude or f"<@{claude}" in part):
            r = HIT_ROOT.search(part)
            out.add((c.group(1), r.group(1) if r else t.group(1)))
    return out


NEXT_PAGE = re.compile(r"cursor:\s*`?([^\s`]+)")


def next_cursor(obj):
    """The cursor for the next page of a Slack result, or None when the result is the last page. The connector says it
    in words, in "pagination_info": "There are more messages in this thread. To view the next page, use cursor: `...`"
    against "There are no more messages in this thread." (a search: "End of results - No more pages available.");
    seen on the real connector on 2026-12-13. A raw Slack API answer has response_metadata.next_cursor instead."""
    if not isinstance(obj, dict):
        return None
    m = NEXT_PAGE.search(obj["pagination_info"]) if isinstance(obj.get("pagination_info"), str) else None
    if m:
        return m.group(1)
    meta = obj.get("response_metadata")
    c = obj.get("next_cursor") or (meta.get("next_cursor") if isinstance(meta, dict) else None)
    return c if isinstance(c, str) and c else None


def result_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def slack_results(path):
    """[(tool input, result text)] for every tool call in the transcript whose tool name contains "slack"."""
    calls, out = {}, []
    for line in open(path, errors="replace"):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        content = (r.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and "slack" in str(b.get("name", "")).lower():
                calls[b.get("id")] = b.get("input") or {}
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls and not b.get("is_error"):
                text = result_text(b.get("content"))
                m = SAVED.search(text)       # a large result is saved to a file and only a preview is in the transcript
                if m and os.path.isfile(m.group(1)):
                    text = open(m.group(1), errors="replace").read()
                out.append((calls[b["tool_use_id"]], text))
    return out


def parse(text):
    """The JSON in a tool result, or None. Tried whole, then from the first { or [."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    m = re.search(r"[\[{]", text)
    try:
        return json.JSONDecoder().raw_decode(text, m.start())[0] if m else None
    except ValueError:
        return None


def chan_of(v):
    if isinstance(v, dict):
        v = v.get("id") or v.get("channel_id")
    return v if isinstance(v, str) and v else None


def messages_in(obj, channel=None):
    """Every dict under obj that looks like a Slack message (has "ts", and "text" or "user"), with its channel."""
    if isinstance(obj, list):
        for x in obj:
            yield from messages_in(x, channel)
    elif isinstance(obj, dict):
        channel = chan_of(obj.get("channel")) or chan_of(obj.get("channel_id")) or channel
        if isinstance(obj.get("ts"), str) and ("text" in obj or "user" in obj):
            yield channel, obj
        for k, v in obj.items():
            if isinstance(v, (list, dict)) and k not in ("blocks", "attachments", "files", "reactions"):
                yield from messages_in(v, channel)


HEAD = re.compile(r"^(?:=== THREAD PARENT MESSAGE ===|--- Reply \d+ of \d+ ---)[ \t]*\n", re.M)
FROM = re.compile(r"^From: .*\(([A-Z][A-Z0-9]+)\)[ \t]*$", re.M)
TS = re.compile(r"^Message TS: (\d+\.\d+)[ \t]*$", re.M)
REPLIES = re.compile(r"=== THREAD REPLIES \(\d+ total\) ===\s*$")
REACTIONS = re.compile(r"Reactions: .*\(\d+\)\s*$")


def thread_text_messages(text, root):
    """Messages from the Slack connector's thread text (slack_read_thread). Each message is a block:
         === THREAD PARENT MESSAGE ===   or   --- Reply 3 of 32 ---
         From: Name <email> (U0123ABC)   a bot posting under an app name has its bot id (B...) here
         Time: ...
         Message TS: 1795449219.051109
         > the text, each line quoted     then, unquoted, "Files: ..." if any
    Only the id is kept from the From line: names and email addresses are left out."""
    out = []
    for part in HEAD.split(text)[1:]:
        f, t = FROM.search(part), TS.search(part)
        if not (f and t) or f.start() > t.start():
            continue
        lines = [("" if l == ">" else l[2:] if l.startswith("> ") else l) for l in part[t.end():].strip("\n").split("\n")]
        lines = [l for l in lines if not REPLIES.match(l)]
        while lines and (not lines[-1].strip() or REACTIONS.match(lines[-1])):
            lines.pop()
        m = dict(ts=t.group(1), thread_ts=root, user=f.group(1), text="\n".join(lines))
        if f.group(1).startswith("B"):
            m["bot_id"] = f.group(1)
        out.append(m)
    return out


def collect(transcript, out, me, claude=None, days=30, other_people=False, scrub=lambda s: s, now=None, until=None):
    """Write threads/, raw/ and index.json under out; return the index (counts only). Slack results are taken from
    the session's record and from the records of the helpers it started. Every thread of the window is kept: there
    is no limit on how many (a limit of 40 was tried and dropped on 2026-11-27)."""
    threads, stats, raw = collections.defaultdict(dict), collections.Counter(), []
    found_by_search, read = set(), set()
    whole, searches, searches_ended = set(), 0, 0   # paging: threads whose last page was read; searches, and those paged to the end
    sources = [(transcript, "main")] + [(p, "helper") for p in helper_records(transcript)]
    for inp, text, source in [(i, t, src) for path, src in sources for i, t in slack_results(path)]:
        stats["slack_results"] += 1
        stats["results_from_" + source] += 1
        obj = parse(text)
        channel = chan_of(inp.get("channel_id")) or chan_of(inp.get("channel"))
        root = inp.get("message_ts") or inp.get("thread_ts")
        if root and channel:
            read.add((channel, root))
            if not next_cursor(obj):         # the last page of this thread; an earlier page names a cursor for the next
                whole.add((channel, root))
        elif isinstance(obj, dict) and isinstance(obj.get("results"), str):
            found_by_search |= search_hits(obj["results"], claude)
            searches += 1
            searches_ended += not next_cursor(obj)
        if isinstance(obj, dict) and isinstance(obj.get("messages"), str) and root:
            found = [(channel, m) for m in thread_text_messages(obj["messages"], root)]
        else:
            found = list(messages_in(obj, channel)) if obj is not None else []
        if not found:
            if root:                         # a thread was read and nothing could be made of it: keep it as it came
                stats["unparsed"] += 1
                raw.append(text)
            else:                            # a search, a profile lookup...: not a thread, never copied
                stats["not_a_thread_read"] += 1
            continue
        for channel, m in found:
            if not channel:
                stats["messages_without_channel"] += 1
                continue
            threads[(channel, m.get("thread_ts") or m["ts"])][m["ts"]] = m
    # the window: `days` days ending now, or ending at `until` (epoch seconds, 00:00 UTC of estimate --until's day) on a
    # rerun, so the same threads are kept whenever it runs
    end = until if until is not None else (now or time.time())
    cutoff = end - days * 86400
    os.makedirs(os.path.join(out, "threads"), exist_ok=True)
    index, keep = [], []
    for (channel, root), msgs in sorted(threads.items()):
        first = msgs.get(root)
        ordered = [msgs[t] for t in sorted(msgs, key=float)]
        why = ("direct_message" if channel.startswith("D") else "no_first_message" if first is None else
               "not_started_by_me" if first.get("user") != me else "before_window" if float(root) < cutoff else
               "after_window" if until is not None and float(root) >= until else
               "claude_not_in_thread" if claude and not any(m.get("user") == claude or f"<@{claude}" in str(m.get("text", "")) for m in ordered)
               else None)
        if why:
            stats["dropped_" + why] += 1
            continue
        keep.append((channel, root, ordered))
    for channel, root, ordered in keep:
        kept, alias = [], {}
        for m in ordered:
            bot = bool(m.get("bot_id") or m.get("subtype") == "bot_message" or (claude and m.get("user") == claude))
            mine = m.get("user") == me
            text = scrub(str(m.get("text", ""))) if (other_people or mine or bot) else SOMEONE_ELSE
            user = m.get("user")
            if not (other_people or mine or bot):
                user = alias.setdefault(user, f"other-{len(alias) + 1}")
            kept.append(dict(ts=m["ts"], user=user, bot=bot, text=text))
        name = f"{channel}-{root.replace('.', '_')}.json"
        with open(os.path.join(out, "threads", name), "w") as fh:
            json.dump(dict(channel=channel, thread_ts=root, started_by_me=True, messages=kept), fh, indent=1)
        index.append(dict(file=name, channel=channel, thread_ts=root, messages=len(kept), read_whole=(channel, root) in whole or (channel, root) not in read,
                          mine=sum(m["user"] == me for m in kept),
                          bot=sum(m["bot"] for m in kept), others=sum(m["user"] != me and not m["bot"] for m in kept)))
    if raw and not other_people:             # raw text cannot be redacted: count it, do not copy it
        stats["unparsed_not_copied"] = stats.pop("unparsed")
        raw = []
    if raw:
        os.makedirs(os.path.join(out, "raw"), exist_ok=True)
        for i, text in enumerate(raw):
            open(os.path.join(out, "raw", f"{i}.txt"), "w").write(scrub(text))
    if found_by_search:   # what the search returned against what was read: a thread the reader missed shows here
        stats["threads_found_by_search"] = len(found_by_search)
        # a thread counts as read only when its last page was: one read in part is "not read", so the skill reads it again
        part = found_by_search & read - whole
        stats["threads_read"] = len(found_by_search & read) - len(part)
        stats["threads_not_read"] = len(found_by_search - read) + len(part)
        if part:
            stats["threads_read_in_part"] = len(part)
    if read - whole - found_by_search:       # read in part, and not among the search's threads (no search in the record)
        stats["threads_read_in_part"] = stats.get("threads_read_in_part", 0) + len(read - whole - found_by_search)
    if searches and not searches_ended:      # no search reached its last page: the list of threads may be short
        stats["search_not_paged_to_end"] = 1
    summary = dict(threads=len(index), channels=len({t["channel"] for t in index}), messages=sum(t["messages"] for t in index),
                   from_others=sum(t["others"] for t in index), other_people_text_included=bool(other_people),
                   window_days=days, window_until=until and time.strftime("%Y-%m-%d", time.gmtime(until)),
                   counts=dict(stats), thread_list=index)
    with open(os.path.join(out, "index.json"), "w") as fh:
        json.dump(summary, fh, indent=1)
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out")
    ap.add_argument("--me", required=True, help="the participant's Slack user id (U...)")
    ap.add_argument("--claude", help="Claude's Slack user id in this workspace")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--until", help="YYYY-MM-DD: the window ends at 00:00 UTC that day (as estimate --until)")
    ap.add_argument("--transcript")
    a = ap.parse_args()
    t = a.transcript or transcript_path()
    if not t:
        raise SystemExit("slack-collect: could not find this session's transcript (CLAUDE_CODE_SESSION_ID is not set)")
    import calendar
    until = calendar.timegm(time.strptime(a.until, "%Y-%m-%d")) if a.until else None
    s = collect(t, a.out, a.me, a.claude, a.days, until=until)
    print({k: v for k, v in s.items() if k != "thread_list"})
