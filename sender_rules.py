"""Sender rules: say who really sent messages that Claude Code's and Codex's logs mark the wrong way (check-my-setup skill, 2026-12-04).

Some participants do not type their instructions into the agent's terminal. They post them on a message board, a Slack
bridge or an orchestrator that delivers them into the session as a channel event or a message from another agent
(`origin.kind: channel` or `peer`, `turnOrigin: peer`, `isMeta: true`). The kit then counts those turns as started by
an agent: they get no human time and no interventions (one participant: 23 hours of human time and 0.1 interventions
per task over 1,531 tasks, 2026-12-03). The reverse also happens: a script that sends prompts as if typed (tmux
send-keys, a wrapper around the terminal) is counted as the person.

A rules file, written with the participant in check-my-setup, says which of these messages are whose. Each rule matches
on how a message is marked and, optionally, on its text, and relabels it:

  {"rules": [{"name": "orrery-from-me",
              "match": {"origin_kind": "channel", "text_regex": "^<channel source=\\"orrery\\"[^>]*verified=\\"true\\""},
              "label": "person",
              "keep_text": "<channel[^>]*>(.*)</channel>"}]}

match (all given keys must hold; at least one): tool ("claude_code" or "codex"; default both), form ("message": an ordinary user record, "queued": a message that
arrived while the agent was working, stored as a queued_command attachment; default both), origin_kind, turn_origin,
is_meta, text_regex (Python re.search, DOTALL), cwd_regex. label: person, agent or script. keep_text (person only): a
regex whose first group is the person's own words, so a wrapper tag does not stay in front of them (the kit does not
count text that starts with "<" as typed).

The rules are applied when a transcript is read (ccusage.read_transcript), to main session transcripts only (Claude
Code's, and Codex threads as codex_adapter.py converts them: typed prompts origin human, messages between Codex agents
origin peer and not typed), before queued messages are turned into user records, so both forms are covered and every
later step sees the same records. A relabelled record carries `relabelled: <rule index>`. Sub-agent transcripts and
Slack threads are not touched.

The rules file stays on the participant's machine (its patterns can hold names). What is shared is how many rules there
were and how many messages each label received (summary_share.json, sender_rules).

  python3 sender_rules.py probe [--days N] [--rules FILE]     the groups of messages not plainly typed, with counts
  python3 sender_rules.py examples GROUP [--n 3] [--days N]   a few clipped texts of one group (shown to the participant)
  python3 sender_rules.py check FILE                          validate a rules file and show the counts before and after
Standard library only.
"""
import argparse
import collections
import copy
import datetime as dt
import glob
import json
import os
import re
import sys

LABELS = ("person", "agent", "script")
FORMS = ("message", "queued")
TOOLS = ("claude_code", "codex")
MATCH_KEYS = ("tool", "form", "origin_kind", "turn_origin", "is_meta", "text_regex", "cwd_regex")
EXAMPLE_CHARS = 300
LEAD = re.compile(r"\s*<([A-Za-z][\w:-]{0,40})((?:\s+[\w:-]+=\"[^\"]{0,80}\")*)")
SOURCE_ATTR = re.compile(r"\b(source|from_type|kind|type)=\"([^\"]{1,40})\"")


class RulesError(ValueError):
    pass


# --- the rules file ----------------------------------------------------------------------------------------------

def load(path):
    """The rules in a rules file, checked; each with its regexes compiled under "_re"."""
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError) as ex:
        raise RulesError(f"cannot read {path}: {ex}")
    return validate(doc)


def validate(doc):
    rules = doc.get("rules") if isinstance(doc, dict) else None
    if not isinstance(rules, list) or not rules:
        raise RulesError('the file must hold {"rules": [ ... ]} with at least one rule')
    out = []
    for i, r in enumerate(rules):
        where = f"rule {i + 1}" + (f" ({r.get('name')})" if isinstance(r, dict) and r.get("name") else "")
        if not isinstance(r, dict):
            raise RulesError(f"{where}: not an object")
        m = r.get("match")
        if not isinstance(m, dict) or not m:
            raise RulesError(f"{where}: needs a non-empty match")
        if set(m) - set(MATCH_KEYS):
            raise RulesError(f"{where}: unknown match key(s) {sorted(set(m) - set(MATCH_KEYS))}; allowed: {list(MATCH_KEYS)}")
        if "tool" in m and m["tool"] not in TOOLS:
            raise RulesError(f"{where}: tool must be one of {list(TOOLS)}")
        if "form" in m and m["form"] not in FORMS:
            raise RulesError(f"{where}: form must be one of {list(FORMS)}")
        if "is_meta" in m and not isinstance(m["is_meta"], bool):
            raise RulesError(f"{where}: is_meta must be true or false")
        if r.get("label") not in LABELS:
            raise RulesError(f"{where}: label must be one of {list(LABELS)}")
        if r.get("keep_text") and r["label"] != "person":
            raise RulesError(f"{where}: keep_text is only for label person")
        rx = {}
        for k in ("text_regex", "cwd_regex", "keep_text"):
            src = m.get(k) if k != "keep_text" else r.get(k)
            if src is None:
                continue
            try:
                rx[k] = re.compile(src, re.DOTALL)
            except re.error as ex:
                raise RulesError(f"{where}: {k} is not a valid regex: {ex}")
        if "keep_text" in rx and rx["keep_text"].groups < 1:
            raise RulesError(f"{where}: keep_text needs one group, (...), around the person's words")
        out.append(dict(r, _re=rx))
    return out


def from_env():
    """The rules named by CCUSAGE_SENDER_RULES, or None. skill_run.py sets it when the participant saved rules."""
    p = os.environ.get("CCUSAGE_SENDER_RULES")
    return load(p) if p else None


# --- matching and relabelling ------------------------------------------------------------------------------------

def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def view(r):
    """(form, origin_kind, turn_origin, is_meta, text) of a record a rule can match, or None: user records with text
    (not tool results, not compaction summaries) and queued_command attachments."""
    if r.get("isSidechain"):
        return None
    if r.get("type") == "user" and not r.get("isCompactSummary"):
        c = (r.get("message") or {}).get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return None
        txt = text_of(c)
        if not txt.strip():
            return None
        o = r.get("origin")
        return "message", (o.get("kind") if isinstance(o, dict) else o), r.get("turnOrigin"), bool(r.get("isMeta")), txt
    a = r.get("attachment") if r.get("type") == "attachment" else None
    if isinstance(a, dict) and a.get("type") == "queued_command":
        p = a.get("prompt")
        txt = p if isinstance(p, str) else text_of(p)
        if not (txt or "").strip():
            return None
        o = a.get("origin")
        return "queued", (o.get("kind") if isinstance(o, dict) else o), a.get("turnOrigin"), bool(a.get("isMeta")), txt
    return None


def matches(rule, r, v=None, tool="claude_code"):
    v = v or view(r)
    if not v:
        return False
    form, kind, to, meta, txt = v
    m, rx = rule["match"], rule["_re"]
    return (m.get("tool", tool) == tool and m.get("form", form) == form and m.get("origin_kind", kind) == kind and m.get("turn_origin", to) == to
            and m.get("is_meta", meta) == meta
            and ("text_regex" not in rx or rx["text_regex"].search(txt) is not None)
            and ("cwd_regex" not in rx or rx["cwd_regex"].search(r.get("cwd") or "") is not None))


def kept_text(rule, txt):
    rx = rule["_re"].get("keep_text")
    if not rx:
        return txt
    m = rx.search(txt)
    return m.group(1).strip() if m and m.group(1) and m.group(1).strip() else txt


def set_text(content, txt):
    """content with its text replaced by txt; images and other blocks kept."""
    if isinstance(content, list):
        rest = [b for b in content if not (isinstance(b, dict) and b.get("type") == "text")]
        return [{"type": "text", "text": txt}] + rest
    return txt


ORIGIN = {"person": ("human", "human", False), "agent": ("peer", "peer", True), "script": ("sdk", "script", False)}


def relabel(r, i, rule, form, txt):
    """A copy of record r relabelled by rule i. The fields set are the ones ccusage.turn_initiator and with_queued read.
    A queued message labelled script, like one from another agent, starts no turn of its own."""
    r = copy.deepcopy(r)
    to, kind, meta = ORIGIN[rule["label"]]
    new = kept_text(rule, txt) if rule["label"] == "person" else txt
    if form == "message":
        r["turnOrigin"], r["isMeta"] = to, meta
        r["origin"] = {"kind": kind}
        msg = r.setdefault("message", {"role": "user"})
        msg["content"] = set_text(msg.get("content"), new)
    else:
        a = r["attachment"]
        a["isMeta"] = meta if rule["label"] != "script" else True
        a["origin"] = {"kind": kind}
        a.pop("turnOrigin", None)
        a["prompt"] = set_text(a.get("prompt"), new)
    r["relabelled"] = i
    return r


def apply(records, rules, tool="claude_code"):
    """records with every record the first matching rule names relabelled (the rest unchanged, same objects). tool:
    claude_code, or codex for a Codex thread as codex_adapter converts it."""
    if not rules:
        return records
    out = []
    for r in records:
        v = view(r)
        hit = next((i for i, rule in enumerate(rules) if matches(rule, r, v, tool)), None) if v else None
        out.append(relabel(r, hit, rules[hit], v[0], v[4]) if hit is not None else r)
    return out


# --- the probe: groups of messages, counts only ------------------------------------------------------------------

def lead(txt):
    """The tag a text starts with, with its source-like attribute ("channel source=orrery"), or ""."""
    m = LEAD.match(txt)
    if not m:
        return ""
    attrs = dict(SOURCE_ATTR.findall(m.group(2) or ""))
    a = next((f" {k}={attrs[k]}" for k in ("source", "from_type", "kind", "type") if k in attrs), "")
    return m.group(1) + a


def signature(r, v, tool="claude_code"):
    """The group a message falls in. An editor note in front of the person's words (ccusage.own_words) does not decide
    the group: the words after it do, as for the analysis (2026-12-14)."""
    import ccusage as cc
    form, kind, to, meta, txt = v
    rest = cc.own_words(txt)
    return (tool, form, kind or "-", to or "-", "not typed" if meta else "typed", lead(rest if rest.strip() else txt) or "(plain text)")


def counted_as(cc, r):
    """How the kit counts this record now: who starts the turn it starts, or that it starts none."""
    if r.get("type") == "attachment":
        r = next((x for x in cc.with_queued([r]) if x.get("type") == "user"), None)
        if r is None:
            return "starts no turn"
    r = cc.unwrap_pasted(r)   # as the analysis reads it (ccusage.read_transcript)
    who = cc.turn_initiator(r, text_of((r.get("message") or {}).get("content")))
    return f"starts a turn: {who}" if who else "starts no turn"


def plain_typed(sig):
    tool, form, kind, to, typed, ld = sig
    return form == "message" and kind == "human" and to in ("human", "-") and typed == "typed" and ld == "(plain text)"


# text the coding tool itself adds (not a message from the person or another agent): folded into one line by the probe
TOOL_TAGS = ("task-notification", "system-reminder", "local-command-caveat", "local-command-stdout", "local-command-stderr",
             "command-name", "command-message", "command-args", "ide_opened_file", "ide_selection", "ide_diagnostics",
             "bash-input", "bash-stdout", "bash-stderr", "user-prompt-submit-hook")


def tool_notice(sig):
    tool, form, kind, to, typed, ld = sig
    return kind == "task-notification" or ld.split(" ")[0] in TOOL_TAGS


def main_transcripts(base=None):
    """[(path, "claude_code")] for Claude Code's main session transcripts."""
    base = base or os.path.join(os.path.abspath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")), "projects")
    return [(f, "claude_code") for f in glob.glob(os.path.join(base, "*", "*.jsonl"))]


def codex_transcripts(work):
    """[(path, "codex")] for this machine's Codex threads, converted under work/codex_projects as the analysis converts
    them (codex_exec runs and approval reviews left out), or [] without Codex logs."""
    src = os.path.join(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"), "sessions")
    if not os.path.isdir(src):
        return []
    import codex_adapter
    out = os.path.join(work, "codex_projects")
    import shutil
    shutil.rmtree(out, ignore_errors=True)
    codex_adapter.convert(src, out, "skip", guardian="skip")
    return [(f, "codex") for f in glob.glob(os.path.join(out, "*", "*.jsonl"))]


def all_transcripts():
    """Claude Code's and Codex's main transcripts (Codex converted into the probe's own work folder)."""
    import ccusage as cc
    return main_transcripts() + codex_transcripts(os.path.join(cc.WORK, "probe"))


def in_window(r, lo):
    ts = r.get("timestamp")
    try:
        return bool(ts) and dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) >= lo
    except ValueError:
        return False


def scan(days, rules=None, files=None):
    """{signature: dict(n, sessions, before: Counter, after: Counter, rule: Counter)} over the main transcripts of the
    last `days` days, and the file count. files: [(path, tool)], default all_transcripts()."""
    import ccusage as cc
    lo = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    groups = collections.defaultdict(lambda: dict(n=0, sessions=set(), before=collections.Counter(),
                                                  after=collections.Counter(), rule=collections.Counter()))
    files = files if files is not None else all_transcripts()
    for f, tool in files:
        recs = [r for r in cc.jl(f) if in_window(r, lo)]
        for r in recs:
            v = view(r)
            if not v:
                continue
            g = groups[signature(r, v, tool)]
            g["n"] += 1
            g["sessions"].add(os.path.basename(f)[:-6])
            g["before"][counted_as(cc, r)] += 1
            if rules:
                hit = next((i for i, rule in enumerate(rules) if matches(rule, r, v, tool)), None)
                g["rule"][hit] += 1
                g["after"][counted_as(cc, relabel(r, hit, rules[hit], v[0], v[4]) if hit is not None else r)] += 1
    return groups, len(files)


def ordered(groups):
    """Groups in a fixed order (plainly typed first, then by size), numbered G1, G2, ..."""
    keys = sorted((s for s in groups if not tool_notice(s)), key=lambda s: (not plain_typed(s), -groups[s]["n"], s))
    return [(f"G{i + 1}", k) for i, k in enumerate(keys)]


def totals(groups, side):
    t = collections.Counter()
    for g in groups.values():
        t.update(g[side])
    return t


def show_counter(c):
    return ", ".join(f"{k}: {v}" for k, v in sorted(c.items(), key=lambda kv: -kv[1])) or "none"


# how the study counts a message, in the words the participant is shown (2026-12-14: a participant could not follow
# "G4", "starts no turn" or "turnOrigin")
PLAIN_COUNT = {"person": "counts as yours", "agent": "counts as another agent's", "script": "counts as a script's",
               "schedule": "counts as a script's (a schedule)"}


def plain_count(k):
    who = k.split(": ", 1)[1] if k.startswith("starts a turn: ") else None
    return PLAIN_COUNT.get(who, f"counts as {who}'s") if who else "not counted as anyone's message"


def show_plain(c):
    t = collections.Counter()
    for k, v in c.items():
        t[plain_count(k)] += v
    return ", ".join(f"{k}: {v}" for k, v in sorted(t.items(), key=lambda kv: -kv[1])) or "none"


def describe(sig):
    """A group of messages in plain words, for the participant: what the log says about where they came from."""
    tool, form, kind, to, typed, ld = sig
    tag = ld.split(" ")[0] if ld != "(plain text)" else ""
    src = ld.split("=", 1)[1] if "=" in ld else ""
    if kind == "human" and to in ("human", "-") and typed == "typed" and ld == "(plain text)":
        what = "messages you typed"
    elif tag == "pasted_content":
        what = "text you pasted"
    elif kind == "channel":
        what = "messages delivered through a channel" + (f" called {src}" if src else "") + " (a message board, chat bridge or similar)"
    elif kind == "peer" or to == "peer":
        what = "messages from another agent session"
    elif kind == "sdk" or to in ("sdk", "script"):
        what = "prompts sent by a program or script (the Agent SDK or claude -p)"
    elif to == "scheduled":
        what = "prompts started by a schedule"
    elif to == "host_synthetic":
        what = "messages the coding tool added itself"
    elif kind == "human" or typed == "typed":
        what = "messages marked as typed" + ("" if kind == "human" else ", with no record of where they came from")
    else:
        what = "messages marked as not typed, with no record of where they came from"
    if tag and tag != "pasted_content":
        what += f", starting with a <{tag}> tag"
    if form == "queued":
        what += ", sent while the agent was working"
    return what + (" (Codex)" if tool == "codex" else "")


def probe(args):
    rules = load(args.rules) if args.rules else None
    groups, nfiles = scan(args.days, rules)
    print(f"probe: {nfiles} session file(s), last {args.days} day(s); messages grouped by how the log marks them")
    if not groups:
        print("probe: no messages found. Check CLAUDE_CONFIG_DIR, or whether this machine is where you use Claude Code.")
        return
    for gid, s in ordered(groups):
        g = groups[s]
        tool, form, kind, to, typed, ld = s
        print(f"{gid}  {describe(s)}: {g['n']} message(s) in {len(g['sessions'])} session(s)")
        print(f"      now: {show_plain(g['before'])}")
        if rules:
            names = {i: (rules[i].get("name") or f"rule {i + 1}") for i in range(len(rules))}
            print(f"      with the rules: {show_plain(g['after'])}  (matched: "
                  + show_counter(collections.Counter({names.get(k, 'no rule'): v for k, v in g['rule'].items()})) + ")")
        print(f"      for rules (not for the participant): [{'Codex' if tool == 'codex' else 'Claude Code'}; "
              f"form {form}; origin_kind {kind}; turn_origin {to}; is_meta {'true' if typed == 'not typed' else 'false'}; "
              f"starts with {ld}]")
    notices = [s for s in groups if tool_notice(s)]
    if notices:
        n = sum(groups[s]["n"] for s in notices)
        changed = sum(sum(v for k, v in groups[s]["rule"].items() if k is not None) for s in notices)
        print(f"also: {n} notice(s) the coding tool added itself in {len(notices)} group(s) (task notifications, reminders, "
              "editor context, command output): not messages from anyone"
              + (f"; WARNING the rules match {changed} of them" if changed else ""))
    print(f"probe: now, in all: {show_plain(totals(groups, 'before'))}")
    if rules:
        print(f"probe: with the rules, in all: {show_plain(totals(groups, 'after'))}")


def examples(args):
    import ccusage as cc
    files = all_transcripts()
    groups, _ = scan(args.days, files=files)
    ids = dict(ordered(groups))
    if args.group not in ids:
        raise SystemExit(f"examples: no group {args.group}; run probe first (groups: {', '.join(ids) or 'none'})")
    want, lo, shown = ids[args.group], dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days), 0
    for f, tool in sorted(files, key=lambda x: os.path.getmtime(x[0]), reverse=True):
        for r in cc.jl(f):
            v = view(r) if in_window(r, lo) else None
            if v and signature(r, v, tool) == want:
                t = " ".join(v[4].split())
                print(f"--- {r.get('timestamp', '')[:16]}  {t[:EXAMPLE_CHARS]}{' …' if len(t) > EXAMPLE_CHARS else ''}")
                shown += 1
                if shown >= args.n:
                    return


def check(args):
    try:
        rules = load(args.file)
    except RulesError as ex:
        raise SystemExit(f"check: {ex}")
    print(f"check: {len(rules)} rule(s), valid")
    args.rules = args.file
    probe(args)


def main(argv=None):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--rules")
    p.set_defaults(fn=probe)
    p = sub.add_parser("examples")
    p.add_argument("group")
    p.add_argument("--n", type=int, default=3)
    p.add_argument("--days", type=int, default=30)
    p.set_defaults(fn=examples)
    p = sub.add_parser("check")
    p.add_argument("file")
    p.add_argument("--days", type=int, default=30)
    p.set_defaults(fn=check)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
