#!/usr/bin/env python3
"""Convert Claude Tag (Claude in Slack) thread exports into Claude Code-shaped transcripts, so the kit reads them
like any other session. Conversation only: the export holds the Slack messages, not the agent's own session log, so
there are no tool calls, tool results or token counts. The judges that need those are not asked (JUDGES.md).

  python3 slack_adapter.py <export_dir> <out_projects_dir>
  python3 slack_adapter.py --census <export_dir>          # counts only, writes nothing

<export_dir> holds threads/<channel>-<thread ts>.json, one file per thread:
  {"channel", "thread_ts", "started_by_me", "messages": [{"ts", "user", "bot", "text"}]}
<out_projects_dir> gets the layout Claude Code uses:
  <out>/slack-<channel>/s<hash>-<channel>-<thread ts>.jsonl      one thread = one session
and <out>/slack_threads.jsonl, one line per thread with the flags the coverage step needs (no text).

What maps to what:
  a message from the person running the kit  -> type=user, origin.kind=human (a turn starts here). A leading
                                                <@U…|Claude> mention becomes "@Claude", so the kit's rule that text
                                                starting with "<" is not typed does not drop it.
  a message from Claude (any bot id)         -> type=assistant, one text block. All bot ids are treated as one agent;
                                                a thread with more than one is flagged (two_agents).
  a progress note ("… (3 of 6 done)")        -> assistant text marked [progress note]; Claude Tag edits these in place
  a message from anyone else                 -> isMeta user record, origin.kind=other_person (never the researcher).
                                                Text as exported: other people's messages are redacted when the logs
                                                are scraped, not here.
  cost                                       -> none: no token counts. Every reply has model "claude-tag", which has no
                                                price, so the kit counts it as unpriced; turns are marked conversation_only.
  end of a turn                              -> system turn_duration: from the person's message to Claude's last reply
                                                before the next message from anyone else. In Claude Tag the agent
                                                posts when it is done, so this is roughly its working time.

Who "the person" is: the thread starter when started_by_me is true, else --me <Slack user id>. A thread with neither
is skipped and counted (no_owner). Slack markup: <url|label> -> "label (url)", <url> -> url, <@U…> -> "@someone".
"""
import argparse, collections, datetime, glob, hashlib, json, os, re

MENTION_CLAUDE = re.compile(r"<@(U[A-Z0-9]+)\|Claude[^>]*>")
MENTION = re.compile(r"<@U[A-Z0-9]+(?:\|[^>]*)?>")
LINK = re.compile(r"<(https?://[^|>]+)\|([^>]+)>")
BARE_LINK = re.compile(r"<(https?://[^>]+)>")
PROGRESS = re.compile(r"\(\d+ of \d+ done\)\s*$")
PROGRESS_LABEL = "[progress note, edited in place by Claude Tag] "


def iso(ts):
    return datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def plain(text):
    """Slack markup to plain text."""
    t = MENTION_CLAUDE.sub("@Claude", text or "")
    t = MENTION.sub("@someone", t)
    t = LINK.sub(r"\2 (\1)", t)
    return BARE_LINK.sub(r"\1", t).strip()


def is_progress(m):
    return m.get("bot") and len(m.get("text") or "") < 200 and bool(PROGRESS.search(m["text"]))


def session_id(channel, thread_ts):
    """Starts with 's' so Slack sessions sort after Claude Code ('0'-'f') and Codex ('x') sessions, with a hash in the
    first eight characters because the kit builds episode ids from them (as codex_adapter.session_id)."""
    key = f"{channel}-{thread_ts}"
    return "s" + hashlib.sha1(key.encode()).hexdigest()[:7] + "-" + key.replace(".", "_")


def owner(thread, me=None):
    msgs = thread.get("messages") or []
    if thread.get("started_by_me") and msgs and not msgs[0].get("bot"):
        return msgs[0]["user"]
    return me


def convert_thread(thread, sid, me):
    """One thread -> (Claude Code-shaped records, flags without text)."""
    cwd = f"/slack/{thread['channel']}"
    out, n = [], 0
    flags = collections.Counter()
    bots = []

    def emit(ts, typ, **kw):
        nonlocal n
        n += 1
        r = dict(type=typ, uuid=f"slack-{sid}-{n}", timestamp=iso(ts), sessionId=sid, cwd=cwd, version="claude-tag")
        r.update(kw)
        out.append(r)

    turn_start = last_reply = None

    def close_turn():
        if turn_start is not None and last_reply is not None:
            emit(last_reply, "system", subtype="turn_duration", durationMs=int(round((float(last_reply) - float(turn_start)) * 1000)))

    for m in sorted(thread.get("messages") or [], key=lambda m: float(m["ts"])):
        if m.get("bot"):
            if m["user"] not in bots:
                bots.append(m["user"])
            progress = is_progress(m)
            flags["progress_notes" if progress else "agent_messages"] += 1
            emit(m["ts"], "assistant", message=dict(role="assistant", model="claude-tag", id=f"slack-{sid}-{m['ts']}",
                 content=[{"type": "text", "text": (PROGRESS_LABEL if progress else "") + plain(m["text"])}]))
            if turn_start is not None:
                last_reply = m["ts"]
        elif m["user"] == me:
            close_turn()
            flags["person_messages"] += 1
            emit(m["ts"], "user", origin={"kind": "human"}, message=dict(role="user", content=plain(m["text"])))
            turn_start, last_reply = m["ts"], None
        else:
            close_turn()
            turn_start = last_reply = None   # replies after another person's message are not timed against our turn
            flags["other_people_messages"] += 1
            emit(m["ts"], "user", isMeta=True, origin={"kind": "other_person"}, message=dict(role="user", content=plain(m["text"])))
    close_turn()
    info = dict(session=sid, channel=thread["channel"], thread_ts=thread["thread_ts"], conversation_only=True,
                agent_ids=len(bots), two_agents=len(bots) > 1, **flags)
    return out, info


def threads(export_dir):
    for path in sorted(glob.glob(os.path.join(export_dir, "threads", "*.json"))):
        with open(path) as fh:
            yield path, json.load(fh)


def convert(export_dir, out, me=None):
    stats = collections.Counter()
    infos = []
    for path, t in threads(export_dir):
        stats["threads"] += 1
        who = owner(t, me)
        if not who:
            stats["skipped_no_owner"] += 1
            continue
        sid = session_id(t["channel"], t["thread_ts"])
        recs, info = convert_thread(t, sid, who)
        if not info.get("person_messages"):
            stats["skipped_no_person_message"] += 1
            continue
        dest = os.path.join(out, f"slack-{t['channel']}", sid + ".jsonl")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w") as fh:
            for r in recs:
                fh.write(json.dumps(r) + "\n")
        infos.append(info)
        stats["written"] += 1
        stats["records"] += len(recs)
        stats["two_agents"] += info["two_agents"]
        stats["other_people_messages"] += info.get("other_people_messages", 0)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "slack_threads.jsonl"), "w") as fh:
        for i in infos:
            fh.write(json.dumps(i) + "\n")
    return dict(stats)


def census(export_dir, me=None):
    stats = collections.Counter()
    for _, t in threads(export_dir):
        who = owner(t, me)
        stats["threads"] += 1
        stats["no_owner"] += not who
        bots = {m["user"] for m in t.get("messages") or [] if m.get("bot")}
        stats["two_agents"] += len(bots) > 1
        for m in t.get("messages") or []:
            stats["progress_notes" if is_progress(m) else "agent_messages" if m.get("bot")
                  else "person_messages" if m["user"] == who else "other_people_messages"] += 1
    return dict(stats)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("export_dir")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--census", action="store_true")
    ap.add_argument("--me", help="your Slack user id, for threads you did not start")
    a = ap.parse_args()
    if a.census:
        print(json.dumps(census(a.export_dir, a.me)))
    elif not a.out:
        ap.error("out_projects_dir is needed unless --census")
    else:
        print(json.dumps(convert(a.export_dir, a.out, a.me)))
