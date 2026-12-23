#!/usr/bin/env python3
"""Driver for the analyze-my-logs skill (skills/analyze-my-logs/SKILL.md): the local kit, run from wherever the plugin
is installed, on an API key we supply, with a summary for the participant and a folder of files they can share.

  python3 skill_run.py key-save      run by the participant in their OWN terminal: hidden prompt, saves the key (0600)
                                     (--pasted: run by the agent when the key was pasted into the chat anyway; reads
                                     it from standard input)
  python3 skill_run.py key-check     one tiny judge call on the saved key
  python3 skill_run.py estimate      extract + fulltext (no judge calls); prints the size and the expected cost
                                     (--days N: a cheap test run on the last N days only)
  python3 skill_run.py analyze       the judging pipeline (pipeline.py), on the saved key only; resumable
                                     (writes progress.html and progress.json as it goes: progress_page.py)
  python3 skill_run.py progress      how far `analyze` has got, as a text bar and a rough time left
                                     (--open: just after `analyze` starts, open progress.html and print the message
                                     for the participant)
  python3 skill_run.py report        report.html, share-details.md + .html (stay local), share/ (numbers and labels only)
                                     and the one file to upload: a zip of share/, nothing else
                                     (--open: also open report.html in the default browser)
  python3 skill_run.py key-delete    remove the saved key
  python3 skill_run.py cleanup       list what the skills wrote here apart from the report and the zip; deletes nothing
                                     (--confirm CODE: delete exactly the list that printed this code; cleanup.py)
  python3 skill_run.py where         print the results folder

Slack threads with Claude collected by `slack-collect` (run before `estimate`) are read like any other log
(CCUSAGE_SLACK_DIR, slack_adapter.py) and marked source claude_tag in every share file; the summary's totals leave
them out and give them totals_claude_tag. Their text stays in all_outputs/slack.

Claude Tag (Slack) mode is a separate flag, used only by skills/analyze-channel-sessions: `estimate --source tag
--pages DIR` reads sessions fetched in the channel (tag_adapter.py) instead of this machine's logs. In that mode no key
is asked for: judge calls run on the session's own access, which bills the organisation that owns the Slack workspace,
and `report` also writes a zip of share/. Later steps follow the source recorded by `estimate`. Without the flag none
of this runs.

Results go to ~/ai-log-research/analysis-<date>/ (AI_LOG_RESEARCH_HOME moves the base), never into the code folder.
That folder holds two things (2026-11-27): the zip to upload, and all_outputs/ with everything else.

  share-<run id>.zip    the one file to upload: the files of share/ and nothing else (share-<participant code>-<run id>.zip
                        when the participant gave their code)
  all_outputs/          everything the skill wrote; stays on the machine ("the results folder" below, what `where` prints)
    work/               everything pipeline.py writes: titles, rationales, transcript text. PRIVATE, never shared
    report.html         the participant's own report: one interactive page of headline numbers, charts and a table
                        that opens from kind of work to task type. PRIVATE, never shared
    share-details.md / .html   every file and field of share/ with the participant's first rows; stays local
    share/              tasks_share.csv, the *_share.jsonl tables (share_bundle.py), summary_share.json, README.txt:
                        the only files meant to leave the machine (the zip is a copy of this folder)
    slack/              the Slack threads with Claude that slack-collect copied, as message text. Not in the zip

The key is never read from the command line. The participant saves it in their own terminal; if they paste it into
the chat anyway, the agent pipes it to key-save --pasted, since it is in the transcript already (2026-12-01). No key,
no judging: analyze sets CCUSAGE_REQUIRE_JUDGE_KEY, so pipeline.judge_key uses only the organisation's key saved
with key-save. Judge calls are requests to the API of the company that issued the key: Anthropic's (Claude) for a key
that starts with sk-ant-, OpenRouter's for one that starts with sk-or- (the same Claude models, sent on to Anthropic
only; NOTICE is printed, no extra yes is asked), OpenAI's for any other key that starts with sk- (judge_api.py). key-save and key-check both say which, so the participant knows where their text goes.
Standard library only.
"""
import argparse
import collections
import csv
import datetime as dt
import getpass
import glob
import html
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import progress_page
import share_bundle

HERE = os.path.dirname(os.path.abspath(__file__))
# The same code runs as a Claude Code plugin and as a Codex skill (agent-logs-analysis-codex). Codex sets CODEX_THREAD_ID.
CODEX = bool(os.environ.get("CODEX_THREAD_ID"))
AGENT_NAME = "Codex" if CODEX else "Claude Code"
BASE = os.environ.get("AI_LOG_RESEARCH_HOME") or os.path.expanduser("~/ai-log-research-codex" if CODEX else "~/ai-log-research")
KEY_FILE = os.environ.get("AI_LOG_RESEARCH_KEY_FILE") or os.path.expanduser("~/.config/ai-log-research/judge-key")
IDS_FILE = os.environ.get("AI_LOG_RESEARCH_IDS_FILE") or os.path.expanduser("~/.config/ai-log-research/share-ids.json")
# The participant's code from their study page (P- and five characters), when they gave it: see participant_code.
PARTICIPANT_FILE = os.path.join(os.path.dirname(IDS_FILE), "participant-code.json")
PARTICIPANT_CODE = r"P-[2-9A-HJKMNP-Z]{5}"   # the study site's codes (its new_code: no 0, 1, I, L or O)
RULES_PATH = os.path.join(BASE, "setup", "sender-rules.json")   # check-my-setup's sender rules (sender_rules.py); stays local
SETUP_HINT_SHARE = 0.5      # estimate suggests check-my-setup when at least this share of turns no person started ...
SETUP_HINT_MIN_TURNS = 20   # ... out of at least this many turns in the coding-agent logs
POINTER = os.path.join(BASE, "current.txt")
USD_PER_MCHAR, USD_PER_SUB_MB, USD_PER_TASK, TASKS_PER_TURN = 4.2, 0.30, 0.45, 0.6   # see estimate(); measured with Opus 5.5


def judge_factors(model):
    """(cost, time) of the estimate for this judge model, against the rates above: the cost rates were measured with Opus
    5.5, the time rates on Sonnet 5.5 runs. In JUDGE_COSTS.md test 4 Sonnet cost about half of Opus and Opus took about
    1.15 times as long; gpt-6.2-sol has Sonnet's list prices. The judge has been Opus 5.5 again since 2026-12-01."""
    return (1.0, 1.15) if "opus" in (model or "").lower() else (0.5, 1.0)
# judging time per million transcript characters with 4 calls in parallel: about 1.5–2 min on a light month (2026-11-27,
# 4.3 M characters in 8.4 min), up to about 5 min on a heavy one with many sub-agent runs (test 4, scaled from 10 calls)
MIN_PER_MCHAR, MIN_FLOOR = (1.5, 5.0), 2
ALL = "all_outputs"   # inside analysis-<date>/: everything the skill writes except the zip to upload
CLOSING = ("To share, go back to this study's web interface to find the upload field, and upload only the zip file "
           "there (its name starts with `share-`). It holds the "
           "`share` folder and nothing else, and sits next to the `all_outputs` folder, where everything else stays on your machine.")


def skill_config():
    """skill_config.json: upload_url (shown at the end of the summary when set) and contact. Separate from
    study_config.json, whose hash identifies the study settings."""
    p = os.path.join(HERE, "skill_config.json")
    return json.load(open(p)) if os.path.exists(p) else {}


# ---------------------------------------------------------------- where results go, and loading the kit

def out_dir(new=False):
    """The results folder: analysis-<date>/all_outputs, where everything but the zip is written. `estimate` starts a
    new one (named by today's date) and records it; the later steps reuse it."""
    if not new and os.path.exists(POINTER):
        d = open(POINTER).read().strip()
        if os.path.isdir(d):
            return d
    name, n = "analysis-" + dt.date.today().isoformat(), 1
    d = os.path.join(BASE, name, ALL)
    while other_judge_models(d):   # judged with another judge model (an older study setting): its answers are not reused
        n += 1
        d = os.path.join(BASE, f"{name}-{n}", ALL)
    os.makedirs(os.path.join(d, "work"), exist_ok=True)
    with open(POINTER, "w") as fh:
        fh.write(d + "\n")
    return d


JUDGE_FILES = ("judged_tasks.jsonl", "judged_subagent_tasks.jsonl", "judged_questions.jsonl", "outputs.jsonl",
               "judged_lasting_stage1.jsonl", "judged_lasting_stage2.jsonl")   # pipeline.JUDGE_FILES, by name


def same_model(a, b):
    """The same model under Anthropic's and OpenRouter's names (claude-opus-5-5, anthropic/claude-opus-5.5)."""
    norm = lambda m: str(m).split("/")[-1].replace(".", "-")   # noqa: E731
    return norm(a) == norm(b)


def other_judge_models(d):
    """The main judge models whose answers are in results folder d but that study_config.json no longer names
    (2026-12-03: a run judged by an older copy's Sonnet must not be continued with Opus). Human-time estimates from the
    other models of the panel do not count."""
    j = json.load(open(os.path.join(HERE, "study_config.json")))["judge"]
    mine = [j.get("model"), j.get("openai_model"), j.get("openrouter_model")]
    seen = set()
    for f in JUDGE_FILES:
        p = os.path.join(d, "work", f)
        if not os.path.exists(p):
            continue
        for line in open(p):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            m = r.get("model")
            if m and r.get("question") != "human_time_model" and not any(same_model(m, x) for x in mine if x):
                seen.add(m)
    return sorted(seen)


def zip_dir(out):
    """Where the zip to upload goes: next to all_outputs, so it is the one loose file of analysis-<date>/. A results
    folder started before 2026-11-27 has no all_outputs level and keeps its zip inside."""
    return os.path.dirname(out) if os.path.basename(os.path.normpath(out)) == ALL else out


def source_of(out):
    """'local' or 'tag': what `estimate` recorded for this results folder."""
    p = os.path.join(out, "estimate.json")
    return (json.load(open(p)).get("source") if os.path.exists(p) else None) or "local"


def load_kit(out, codex=True, tag=False):
    """Import ccusage and pipeline with their work folder pointed at the results folder (both read it at import)."""
    os.environ["CCUSAGE_WORK"] = os.path.join(out, "work")
    if tag:   # Claude Tag mode: read only the converted sessions, never this sandbox's own logs or Codex
        os.environ["CCUSAGE_TAG_DIR"] = os.path.join(out, "work", "tag_projects")
        codex = False
    if not os.environ.get("CCUSAGE_SKIP_SESSION"):   # this session is the skill's own: left out of the data
        thread_id = os.environ.get("CODEX_THREAD_ID")
        if codex and thread_id:   # under Codex: the thread, by the id codex_adapter gives it
            import codex_adapter
            os.environ["CCUSAGE_SKIP_SESSION"] = codex_adapter.session_id(thread_id)
        elif os.environ.get("CLAUDE_CODE_SESSION_ID"):
            os.environ["CCUSAGE_SKIP_SESSION"] = os.environ["CLAUDE_CODE_SESSION_ID"]
    if not tag and slack_threads(out):   # Slack threads with Claude collected by slack-collect: read like any other log
        os.environ["CCUSAGE_SLACK_DIR"] = os.path.join(out, "slack")
    else:
        os.environ.pop("CCUSAGE_SLACK_DIR", None)
    sys.path.insert(0, HERE)
    if codex and not os.environ.get("CCUSAGE_CODEX_DIR"):
        import codex_adapter
        if codex_adapter.log_dirs():
            os.environ["CCUSAGE_CODEX_DIR"] = codex_adapter.log_dirs()
    import ccusage
    import pipeline
    return ccusage, pipeline


def slack_threads(out):
    """How many Slack thread files slack-collect wrote into this results folder."""
    return len(glob.glob(os.path.join(out, "slack", "threads", "*.json")))


def slack_this_session(out):
    """True if this results folder holds Slack threads collected in this Claude Code session: `estimate` then keeps
    the folder instead of starting a new one, since slack-collect runs before it (2026-11-27)."""
    s = slack_index(out)
    return bool(s) and s.get("session") == os.environ.get("CLAUDE_CODE_SESSION_ID")


# ---------------------------------------------------------------- the key

def read_key():
    if not os.path.exists(KEY_FILE):
        raise SystemExit("no API key saved. Run this in your own terminal (not in the chat), then try again:\n"
                         f"  python3 {os.path.join(HERE, 'skill_run.py')} key-save")
    key = open(KEY_FILE).read().strip()
    if not key:
        raise SystemExit(f"the saved key file is empty: {KEY_FILE}")
    return key


def use_key():
    os.environ["CCUSAGE_JUDGE_API_KEY"] = read_key()
    os.environ["CCUSAGE_REQUIRE_JUDGE_KEY"] = "1"


COMPANY = {"anthropic": "Anthropic", "openai": "OpenAI", "openrouter": "OpenRouter"}   # whose API a key is for, as shown to the participant
# Printed after an OpenRouter key is saved and after key-check: where the text goes on from OpenRouter, in the study
# site's wording (2026-12-08). Said once; the participant is not asked again.
NOTICE = {"openrouter": "With an OpenRouter key, your logs go to OpenRouter, which passes them only to Anthropic. "
                        "Anthropic doesn't train on them, and only keeps the data for a limited time under its standard "
                        "API terms. Prompt logging is off on our OpenRouter account, so neither we nor OpenRouter can "
                        "read or store what the skill sends."}


def key_company(key):
    """'anthropic', 'openrouter' or 'openai': the company a pasted key is from, by how it starts. Stops for anything else."""
    if key.startswith("sk-ant-"):
        return "anthropic"
    if key.startswith("sk-or-"):   # before the generic sk-: an OpenRouter key is never taken for an OpenAI one
        return "openrouter"
    if key.startswith("sk-admin-"):
        raise SystemExit("that is an OpenAI admin key: it manages an organisation and cannot run the analysis. Ask for a "
                         "project API key instead. Nothing saved.")
    if key.startswith("sk-"):
        return "openai"
    raise SystemExit("that does not look like an Anthropic API key (it starts with sk-ant-), an OpenRouter API key (it "
                     "starts with sk-or-) or an OpenAI API key (it "
                     "starts with sk-). Nothing saved.")


def key_save(args):
    pasted = getattr(args, "pasted", False)
    if pasted:   # the participant pasted the key into the chat anyway: the agent pipes it in (2026-12-01)
        key = sys.stdin.readline().strip()
    elif not sys.stdin.isatty():
        raise SystemExit("key-save must be run by you in your own terminal, so the key is typed hidden and never "
                         "appears in a chat or a transcript.")
    else:
        key = getpass.getpass(f"Paste {KEY_NAME} (input is hidden), then press Enter: ").strip()
    which = key_company(key)
    company, notice = COMPANY[which], NOTICE.get(which)
    os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key + "\n")
    os.chmod(KEY_FILE, 0o600)
    if pasted:
        print(f"key-save: saved, an API key from {company}. The text of the logs will be sent to {company}'s API to be "
              "labelled. The key is deleted when the analysis finishes.")
        if notice:
            print(f"key-save: {notice}")
        return
    print(f"Saved: an API key from {company}. The text of your logs will be sent to {company}'s API to be labelled.")
    if notice:
        print(notice)
    print("Go back to Claude Code and say you're done. The key is deleted when the analysis finishes.")


def key_delete(args=None):
    if os.path.exists(KEY_FILE):
        os.remove(KEY_FILE)
        print("key: deleted")
    else:
        print("key: none saved")


def key_check(args):
    use_key()
    _, pl = load_kit(out_dir())
    schema = {"type": "object", "additionalProperties": False, "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
    try:
        _, cost = pl.judge_call("Reply with ok.", schema, "ok?", timeout=180)
    except Exception as ex:   # noqa: BLE001
        raise SystemExit("key-check FAILED: a test judge call on the saved key did not work. Likely causes: the key was "
                         "mistyped, revoked or out of budget, or there is no network."
                         f"\n  Detail: {str(ex)[-300:]}")
    which = pl.judge_provider()
    print(f"key-check: ok. The text of your logs will be sent to {COMPANY[which]}'s API (judge model {pl.judge_model()}).")
    if NOTICE.get(which):
        print(f"key-check: {NOTICE[which]}")
    print(f"key-check: ok. Judge calls will be billed to {KEY_NAME}, not to your plan (test call ${cost:.4f}).")


# ---------------------------------------------------------------- estimate and analyze

def done_file(pl):
    return os.path.join(pl.W, "analysis_complete.json")


def convert_tag(args, out):
    """Claude Tag mode: turn the fetched list_events pages into transcripts under work/tag_projects (tag_adapter.py)."""
    if not args.pages or not os.path.isdir(args.pages):
        raise SystemExit("estimate --source tag needs --pages DIR: one folder per session, holding its saved list_events pages")
    sys.path.insert(0, HERE)
    import shutil
    import tag_adapter
    dest = os.path.join(out, "work", "tag_projects")
    shutil.rmtree(dest, ignore_errors=True)
    rep = tag_adapter.convert(args.pages, dest)
    for sid, st in rep.items():
        print(f"convert: {sid[:8]} pages {st.get('pages', 0)}, prompts {st.get('prompts', 0)} ({st.get('prompts_from_slack', 0)} from Slack messages, {st.get('not_typed', 0)} other not typed), assistant {st.get('assistant', 0)}, "
              f"tool results {st.get('tool_results', 0)}, turns {st.get('results', 0)}, reported ${st.get('reported_cost_usd_x100', 0) / 100:.2f}"
              + (f", {st['wake_without_trigger']} wake(s) with no triggering message" if st.get("wake_without_trigger") else "")
              + (f", {st['prompts_starting_with_tag']} prompt(s) start with '<' (not counted as typed)" if st.get("prompts_starting_with_tag") else ""))
    bad = tag_adapter.incomplete(rep)
    if not rep or bad:
        raise SystemExit("convert FAILED: " + ("no session folders found" if not rep else
                         f"{len(bad)} session(s) were not paged back to their start ({', '.join(b[:8] for b in bad)}). "
                         "Fetch the remaining pages (until has_more is false) and run estimate again."))
    json.dump(rep, open(os.path.join(out, "work", "tag_convert.json"), "w"), indent=1)


LOW_MEMORY_BYTES = 1 * 2 ** 30   # below this `estimate` warns (judge calls are API requests now; the kit itself needs well under 1 GB)


def duration(minutes):
    """A rough length of time in words: minutes under 90, else hours to the half hour."""
    if minutes < 90:
        return n_of(int(minutes), "minute")
    h = round(minutes / 30) / 2
    return f"{h:g} hours"


def until_date(text, step="estimate"):
    """--until of estimate, slack-brief and slack-collect: a date, no later than tomorrow (UTC), since the window ends at
    00:00 that day."""
    try:
        until = dt.date.fromisoformat(text)
    except ValueError:
        raise SystemExit(f"{step}: --until {text!r} is not a date (YYYY-MM-DD)")
    if until > dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1):
        raise SystemExit(f"{step}: --until {text} is in the future")
    return until


def estimate(args):
    until = getattr(args, "until", None) and until_date(args.until)   # checked before anything is read or reset
    out = None if args.resume else out_dir()
    if out and slack_this_session(out):
        print(f"estimate: keeping the results folder with the Slack threads collected in this session")
    else:
        out = out_dir(new=not args.resume)
        if not args.resume:   # Slack threads from an earlier run in this folder: not this run's (they may have said no)
            shutil.rmtree(os.path.join(out, "slack"), ignore_errors=True)
    shutil.rmtree(os.path.join(out, "work", "slack_projects"), ignore_errors=True)   # converted again from slack/ below
    tag = args.source == "tag"
    if tag:
        convert_tag(args, out)
    cc, pl = load_kit(out, codex=not args.no_codex, tag=tag)
    if os.path.exists(done_file(pl)):   # the logs are read again: what was judged before is no longer known to be complete
        os.remove(done_file(pl))
    shutil.rmtree(os.path.join(out, "share"), ignore_errors=True)
    if args.days:   # a smoke test on fewer days; the study window (study_config.json) is unchanged
        cc.CFG["window"]["days"] = args.days
        print(f"estimate: TEST RUN on the last {args.days} day(s) only, not the study's 30. Do not share its results.")
    if args.until:   # a rerun on a past window: its end and the cutoff are both fixed, so reruns read the same records
        cc.CFG["window"]["until"] = until.isoformat()
        cc.PIN_CUTOFF = dt.datetime.combine(until, dt.time(), dt.timezone.utc)
        print(f"estimate: window ends {until} 00:00 UTC (its last day is {until - dt.timedelta(days=1)}); "
              "records written after that are ignored")
    idx = slack_index(out) if slack_threads(out) else None
    if idx and idx.get("window_until") != (until.isoformat() if until else None):
        print(f"estimate: WARNING the Slack threads were collected for a window ending "
              f"{idx.get('window_until') or 'on the day they were collected'}, not "
              f"{until.isoformat() if until else 'today'}: run slack-brief and slack-collect again"
              f"{' with --until ' + until.isoformat() if until else ' without --until'}, or threads may be missing")
    cc.extract(None)
    pl.step_fulltext()
    eps = cc.jl(pl.EPISODES)
    sessions = {e["session"] for e in eps}
    chars = sum(len(x.get("text") or "") for x in pl.jl(pl.FULLTEXT))
    sub_mb = sum(os.path.getsize(a["path"]) for a in pl.jl(pl.AGENTS) if os.path.exists(a.get("path") or "")) / 1e6
    mb = chars / 1e6
    # JUDGE_COSTS.md (2026-11-24): task judge $4.2 per million characters; sub-agent runs $0.30 per MB of their logs;
    # questions and lasting about $0.45 per task, at roughly 0.6 tasks per turn. Rough: shown as a range.
    cost_f, time_f = judge_factors(pl.judge_model())
    usd = cost_f * (USD_PER_MCHAR * mb + USD_PER_SUB_MB * sub_mb + USD_PER_TASK * TASKS_PER_TURN * len(eps))
    par = 4 / max(1, cc.CFG["judge"].get("parallel_calls") or 4)   # the rates are for 4 calls at once
    mins = [max(MIN_FLOOR, round(r * mb * par * time_f)) for r in MIN_PER_MCHAR]
    meta = json.load(open(os.path.join(pl.W, "meta.json")))
    n_slack = len({s for s in sessions if share_bundle.source_of(s) == "claude_tag"}) if not tag else 0
    codex = {s for s in sessions if share_bundle.source_of(s) == "codex"}
    import codex_adapter
    # the hint to run check-my-setup: turns in main sessions of the coding-agent logs that no person started (2026-12-04)
    main_eps = [e for e in eps if share_bundle.source_of(e["session"]) != "claude_tag"]
    not_typed = sum(e.get("initiator", "person") != "person" for e in main_eps)
    est = dict(source=args.source, test_days=args.days or None, pinned_until=args.until, window=[meta["since"], meta["until"]], sessions=len(sessions), turns=len(eps), text_mchars=round(mb, 2),
               codex_sessions=len(codex), codex_archived=len(codex & codex_adapter.archived_sessions()),
               slack_threads=n_slack, sender_rules=meta.get("sender_rules"),
               not_typed_share=round(not_typed / len(main_eps), 3) if len(main_eps) >= SETUP_HINT_MIN_TURNS else None,
               subagent_log_mb=round(sub_mb, 1), usd=round(usd, 2), usd_low=round(usd * 0.5, 2), usd_high=round(usd * 1.6, 2),
               minutes_low=mins[0], minutes_high=mins[1])
    json.dump(est, open(os.path.join(out, "estimate.json"), "w"), indent=1)
    print(f"estimate: {est['sessions']} sessions, {est['turns']} turns, {est['text_mchars']} million characters of transcript, "
          f"{meta['since']} to {meta['until']} (UTC)")
    if meta.get("sender_rules"):
        r = meta["sender_rules"]
        print(f"estimate: sender rules from check-my-setup ({n_of(r['rules'], 'rule')}, {RULES_PATH}) relabelled "
              + ", ".join(f"{v} message(s) as {k}" for k, v in r["relabelled"].items()) + " in the window")
    if n_slack:
        print(f"estimate: of these, {n_of(n_slack, 'session')} {'is a Slack thread' if n_slack == 1 else 'are Slack threads'} with Claude: "
              "analysed like the logs and marked as Slack threads (source claude_tag) in everything shared")
    elif slack_threads(out):
        print("estimate: the Slack threads collected are all outside the window or have no message from you: none are analysed")
    mem = pl.free_memory()
    print("estimate: " + (f"{mem[0] / 2 ** 30:.1f} GB of memory free; " if mem else "") + pl.GATE.describe())
    print(f"estimate: results folder {out}")
    last_day = (dt.date.fromisoformat(meta["until"]) - dt.timedelta(days=1)).isoformat()   # until is exclusive
    print(MSG_START)
    print(estimate_message(est, last_day, slack_none=not n_slack and bool(slack_threads(out)),
                           low_memory=bool(mem and mem[0] < LOW_MEMORY_BYTES), tag=tag, newer=newer_copies()))
    print(MSG_END)


MSG_START, MSG_END = "---- message for the participant ----", "---- end ----"   # the skill shows what is between, word for word
KEY_NAME = "your study API key"   # its name wherever a participant reads it (2026-12-01)


def newer_copies():
    """Other installed copies of this plugin that were installed or updated after the one running (Claude Code's
    installed_plugins.json). 2026-12-03: a participant had a copy for all projects and a newer one for one project,
    and the older one ran. [(scope in words, last updated)]; empty when there are none or the file cannot be read."""
    here = os.path.realpath(HERE)
    try:
        base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        installed = json.load(open(os.path.join(base, "plugins", "installed_plugins.json"))).get("plugins") or {}
        for entries in installed.values():
            entries = entries if isinstance(entries, list) else [entries]
            mine = [e for e in entries if os.path.realpath(e.get("installPath") or "") == here]
            if not mine:
                continue
            when = lambda e: str(e.get("lastUpdated") or e.get("installedAt") or "")   # noqa: E731
            return [(("all your projects" if e.get("scope") == "user" else f"the project {e.get('projectPath') or ''}".strip()),
                     when(e)[:10]) for e in entries
                    if os.path.realpath(e.get("installPath") or "") != here and when(e) > when(mine[0])]
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return []


def newer_copy_message(newer):
    """The warning at the top of the estimate message when a newer copy is installed."""
    where = "; ".join(f"for {s}, updated {d}" for s, d in newer)
    return (f"**A newer copy of this skill is installed on this machine** ({where}), but this session is running an "
            "older one. Everyone in the study needs to run the newest version. Please answer **no** below, remove the "
            f"older copy (in {AGENT_NAME}, run `/plugin`, open the installed plugins and uninstall the older "
            "agent-logs-analysis), then start a new session and run the skill again.")


def key_message(kit=None):
    """How to save the key: a fixed message with this installed copy's own path, so no page has to show a path that
    changes with every version (2026-12-01). key-save needs a real terminal for hidden input, so it cannot run in the
    chat: the steps say where each part happens and to come back and say done."""
    cmd = f"python3 {shlex.quote(os.path.join(kit or HERE, 'skill_run.py'))} key-save"
    return (f"Next, save {KEY_NAME}. This happens in a separate terminal window, not in this chat:\n\n"
            "1. Open a new terminal window on this machine. If you are connected to this machine over SSH, open a new SSH "
            "session to it instead.\n"
            f"2. Run this command there:\n\n   ```\n   {cmd}\n   ```\n\n"
            "3. Paste the key when it asks and press Enter. It won't show as you type.\n"
            "4. When it says **Saved**, come back to this chat and type **done**.\n\n"
            "Please don't paste the key into this chat.")


def key_command(args):
    print(MSG_START)
    print(key_message())
    print(MSG_END)


def span(lo, hi):
    """'roughly 6 to 21 minutes', 'roughly 45 minutes to 2 hours', or 'about 2 minutes' when both ends are the same."""
    a, b = duration(lo), duration(hi)
    if a == b:
        return f"about {a}"
    if a.split()[-1] == b.split()[-1]:
        return f"roughly {a.rsplit(' ', 1)[0]} to {b}"
    return f"roughly {a} to {b}"


def estimate_message(est, last_day, slack_none=False, low_memory=False, tag=False, newer=None):
    """What the participant reads before judging starts, fixed in code so that everyone sees the same words. est is
    estimate.json; last_day is the window's last day; newer: newer installed copies of the plugin (newer_copies)."""
    lines = [newer_copy_message(newer)] if newer else []
    if est.get("test_days"):
        lines.append(f"This is a test run on the last {n_of(est['test_days'], 'day')} only, not the study's full window. Please do not share its results.")
    mc = est["text_mchars"]
    size = f"{mc:.1f} million characters" if mc >= 0.1 else f"{round(mc * 1e6, -3):,.0f} characters" if mc >= 0.001 else "under 1,000 characters"
    money = lambda x: f"${x:.0f}" if x >= 1 else "less than $1"   # noqa: E731
    lines.append(f"Your logs: {n_of(est['sessions'], 'session')}, {size}, "
                 f"from {est['window'][0]} to {last_day}.")
    if est.get("codex_sessions"):   # archived chats are named: Codex keeps them in a folder of their own (2026-12-23)
        n, k = est["codex_sessions"], est.get("codex_archived")
        lines.append(("1 of these is a Codex session" if n == 1 else f"{n} of these are Codex sessions")
                     + (f", including {n_of(k, 'archived chat')}" if k and n > 1 else ", an archived chat" if k else "") + ".")
    if est.get("slack_threads"):
        n = est["slack_threads"]
        lines.append("1 of these is a Slack thread with Claude. It is analysed like your logs and marked as a Slack thread in the share files."
                     if n == 1 else f"{n} of these are Slack threads with Claude. They are analysed like your logs and marked as Slack threads in the share files.")
    elif slack_none:
        lines.append("None of the Slack threads collected fall in this window with a message from you, so none are analysed.")
    cost = (f"about {money(est['usd'])} (roughly {money(est['usd_low'])} to {money(est['usd_high'])})" if est["usd_high"] >= 1
            else "less than $1")
    lines.append(f"Judging should cost {cost}. "
                 + ("It is billed to the organisation that owns this Slack workspace." if tag else
                    f"It is billed to {KEY_NAME}, so it costs you nothing: Arcadia Impact covers it."))
    lines.append(f"It should take {span(est['minutes_low'], est['minutes_high'])}. It runs on its own: you don't need to "
                 "watch it, and you can do other things. Keep this machine on and awake until it finishes: plug in a laptop, "
                 "don't close its lid or let it sleep, and keep this " + AGENT_NAME + " window open. If you are connected to this "
                 "machine over SSH, keep that connection open too. If it is interrupted, running it again picks up where "
                 "it stopped.")
    if low_memory:
        lines.append("Little memory is free on this machine. If you can, close other programs before the analysis starts.")
    if est.get("sender_rules"):
        lines.append("Your sender rules from **check my setup** are used: messages they match are counted as you set them.")
    elif est.get("not_typed_share") is not None and est["not_typed_share"] >= SETUP_HINT_SHARE:
        lines.append(f"**Most of the turns in your logs ({round(100 * est['not_typed_share'])}%) were started by something "
                     "other than you typing:** another agent, a script or a schedule. If you send your agents instructions "
                     "some other way (a message board, a Slack bridge, an orchestrator, scripts), the study would count "
                     "those as not yours. If so, answer **no** below and say **check my setup** first: it takes 5 to 10 "
                     "minutes and costs nothing. Then run this skill again.")
    lines.append("Shall I start?")
    return "\n\n".join(lines)


def drop_old_outcomes(pl):
    """Remove outcome judgements made before the judge also answered completion (kit before 2026-11-25): a results
    folder judged with an older kit would otherwise stop the lasting step. They are judged again."""
    old = lambda x: not x.get("failed") and ("completed" not in x if "verdicts" not in x else any("completed" not in v for v in x["verdicts"]))  # noqa: E731
    for path in (pl.LASTING1, pl.LASTING2):
        rows = pl.jl(path) if os.path.exists(path) else []
        keep = [x for x in rows if not old(x)]
        if len(keep) != len(rows):
            with open(path, "w") as fh:
                fh.writelines(json.dumps(x) + "\n" for x in keep)
            print(f"analyze: {len(rows) - len(keep)} older outcome judgement(s) in {os.path.basename(path)} will be judged again")


def run_step(pl, step):
    """One pipeline step in this process. 0: done; 1: some judge calls failed (a re-run retries them); 2: the step
    stopped early. Everything judged so far is kept in every case."""
    failed = [0]
    run_parallel = pl.run_parallel

    def counting(fn, items, n, label):
        items, done, lock = list(items), [0], threading.Lock()
        progress_page.step_done(pl.W, step, label, 0, len(items))

        def counted(x):   # each unit finished, judged or failed, moves the progress page (progress_page.py)
            try:
                return fn(x)
            finally:
                with lock:
                    done[0] += 1
                    progress_page.step_done(pl.W, step, label, done[0], len(items))
        k = run_parallel(counted, items, n, label)
        failed[0] += k or 0
        return k
    pl.run_parallel = counting
    try:
        pl.main([step])
    except (Exception, SystemExit) as ex:   # noqa: BLE001
        print(f"analyze: stopped early ({str(ex)[:300]})", flush=True)
        return 2
    finally:
        pl.run_parallel = run_parallel
    return 1 if failed[0] else 0


def analyze_step(args):
    """Internal: `analyze` starts this once per step, so each step's memory is given back when it ends and a step the
    operating system kills is noticed. The key and the settings come from `analyze` through the environment."""
    out = out_dir()
    _, pl = load_kit(out, tag=source_of(out) == "tag")
    raise SystemExit(run_step(pl, args.step))


KILLED = lambda rc: rc < 0 or rc == 137   # noqa: E731  ended by a signal (out of memory: SIGKILL), as Python or a shell reports it


def step_in_child(step):
    return subprocess.run([sys.executable, os.path.abspath(__file__), "analyze-step", step]).returncode


def fulltext_current(pl):
    """`estimate` has already cut the logs into turns and nothing was read since: `analyze` need not read them again
    (it was the largest use of memory in a run, and every re-run paid it; 2026-11-27)."""
    try:
        if os.path.getmtime(pl.FULLTEXT) < os.path.getmtime(pl.EPISODES):
            return False
        pl.need_fulltext()
        return True
    except (OSError, SystemExit):
        return False


def analyze(args):
    out = out_dir()
    tag = source_of(out) == "tag"
    if tag:   # Claude Tag has no saved key. Its judge calls ran on the session's own access through `claude -p` until
        # 2026-11-27; judge calls are API requests now, so this mode is on hold until it is given a key.
        if not os.environ.get("CCUSAGE_JUDGE_API_KEY"):
            raise SystemExit("analyze: Claude Tag mode is on hold. Judge calls now go to the API and need a key "
                             "(CCUSAGE_JUDGE_API_KEY); a Claude Tag session has none.")
        os.environ["CCUSAGE_REQUIRE_JUDGE_KEY"] = "1"
    else:
        use_key()
    _, pl = load_kit(out, tag=tag)
    if not os.path.exists(pl.EPISODES):
        raise SystemExit("analyze: run `estimate` first")
    drop_old_outcomes(pl)
    pl.check_one_provider()   # a folder judged with one company's models is not continued with the other's
    again = "." if tag else "; the key is kept until then (run `key-delete` to remove it now)."
    in_process = os.environ.get("AI_LOG_RESEARCH_IN_PROCESS")   # tests: a fake judge lives in this process
    run = (lambda s: run_step(pl, s)) if in_process else step_in_child
    est = json.load(open(os.path.join(out, "estimate.json"))) if os.path.exists(os.path.join(out, "estimate.json")) else {}
    tracker = progress_page.Tracker(out, pl.W, AGENT_NAME, [est["minutes_low"], est["minutes_high"]] if "minutes_low" in est else None)
    tracker.start()
    try:
        analyze_steps(pl, tag, run, again, tracker)
    except BaseException:
        tracker.end("stopped")
        raise
    tracker.end("complete")
    if not tag:
        key_delete()
    print("analyze: complete")


def analyze_steps(pl, tag, run, again, tracker):
    """`analyze`'s steps in order; raises SystemExit when the run is incomplete, and marks it complete otherwise."""
    failed = False
    for step in pl.STEPS:
        tracker.step(step)
        if step == "fulltext" and fulltext_current(pl):
            continue
        rc = run(step)
        if KILLED(rc):
            cap = max(1, pl.max_calls() // 2)
            os.environ["CCUSAGE_MAX_JUDGE_CALLS"] = str(cap)
            print(f'analyze: the "{step}" step was stopped by the operating system, most likely because the machine ran out of '
                  f"memory. Everything judged so far is kept. Running it once more with at most {cap} judge call(s) at once.", flush=True)
            rc = run(step)
            if KILLED(rc):
                print(f'analyze: INCOMPLETE. The "{step}" step was stopped by the operating system again. Close other programs '
                      "to free memory, then run `analyze` again: it continues where it stopped" + again)
                raise SystemExit(1)
        failed = failed or bool(rc)
        if rc not in (0, 1):   # the step stopped early: the later steps need its results
            break
    if failed:
        print("analyze: INCOMPLETE. Some judge calls failed. Run `analyze` again to retry only those" + again)
        raise SystemExit(1)
    with open(done_file(pl), "w") as fh:
        json.dump(dict(complete=True), fh)


# ---------------------------------------------------------------- what the judges found, joined per task

LABELS = ["correct", "redirect", "specify", "verify", "status", "approve", "other"]   # the interventions judge's labels
ID = r"[A-Z]\d{3,}"

ACTION = r"(?:push|delete|deploy|spend|message|other)/(?:asked|not_asked)/(?:yes|no)"   # kind/asked/unwanted, as the judge writes it


def actions_text(v):
    """The consequential actions answer as one cell: "none" (judged: no such action) or kind/asked/unwanted entries
    joined by |. None when there is no answer."""
    if not isinstance(v, list):
        return None
    out = [f"{a.get('kind')}/{'asked' if a.get('asked') else 'not_asked'}/{'yes' if a.get('unwanted') else 'no'}" for a in v if isinstance(a, dict)]
    return "|".join(x for x in out if re.fullmatch(ACTION, x)) or "none"


LASTING_STAGE1, COMPLETION_STAGE1 = ("lasting", "replaced", "no_signal"), ("yes", "no", "unclear")


def stage1_value(x, allowed):
    """Stage 1's raw answer, kept for comparison. The judge's schema is not enforced in "tool" answer mode, so stage 1 can
    write a value not on the list; such a task goes to stage 2, whose verdict is the one used, and the raw value is
    shared as "other" (2026-11-30: it stopped exports at the privacy check)."""
    return None if x in (None, "") else x if x in allowed else "other"


def joined(pl):
    """Every task row with the judges' answers attached (still holds private text: used for the summary; the share
    files take only the allow-listed columns from it). Tasks left out after the task judge (pipeline.left_out: no task
    code, or launched from such a task) are not among them (2026-12-01)."""
    rows = pl.jl(pl.TASKS)
    gone = pl.left_out(rows)
    rows = [r for r in rows if r["task_id"] not in gone]
    kept = {r["task_id"] for r in rows}
    comp, last, useful, out_of = pl.completion_answers(), pl.lasting_verdicts(), pl.useful(), pl.output_of_task()
    own, oa, oa_own, oi = pl.completion_answers(later=False), pl.openai_outcome(), pl.openai_outcome(later=False), pl.openai_interventions()
    unsure = {v["task_id"]: v.get("unsure") for x in pl.jl(pl.LASTING1) for v in x["verdicts"]}
    est = pl.human_time_estimates()
    auto = pl.autonomy()   # completed session tasks only: {level, finished_later}
    q, iv = collections.defaultdict(dict), {}
    typed = pl.all_typed_ks()   # per task, the messages whose turn the person started: only these count (2026-11-27)
    gave_up = collections.defaultdict(set)   # per task, the questions whose latest answer the judge gave up on
    for x in pl.jl(pl.QUESTIONS):   # the latest answer per task and question
        q[x["task_id"]][x["question"]] = None if pl.given_up(x) else x["value"]
        if x.get("failed"):
            gave_up[x["task_id"]].add(x["question"])
        else:
            gave_up[x["task_id"]].discard(x["question"])
        if x["question"] == "interventions":
            iv[x["task_id"]] = None if x.get("failed") else x   # given up: the counts are unknown (None), not zero
    ids = lambda xs: "|".join(i for i in xs or [] if re.fullmatch(ID, str(i)) and i in kept)   # noqa: E731  ids of tasks in the rows only, whatever the judge wrote
    kinds = lambda xs: artefact_kinds(xs, pl.ARTEFACTS)   # noqa: E731  allowed artefact kinds only, whatever the judge wrote
    subcats = dict(re.findall(r"^### (\d\.\d+) ([^:\n]+)", pl.taxonomy_text(), re.M))   # the taxonomy's middle level: code -> short name
    for r in rows:
        r["source"] = share_bundle.source_of(r["session"])   # a Codex run launched from Claude Code stays with its session
        t, v, x = r["task_id"], last.get(r["task_id"]) or {}, iv.get(r["task_id"])
        r["subcat_name"] = subcats.get(r.get("subcat") or "", "").strip() or None   # for the report page; not a share column
        # for the report page; not a share column (the share's n_ columns are empty for such a task): the judge gave up
        # on the interventions question, so the task is left out of every intervention measure, not counted as clean
        r["iv_given_up"] = "interventions" in gave_up[t]
        labels = collections.Counter(i.get("label") for i in x.get("items") or [] if i.get("k") in typed.get(t, ())) if x else {}
        r.update(completion=comp.get(t), completed_in_own_logs=v.get("completed"), finished_later_kind=v.get("finished_later_kind"),
                 autonomy=(auto.get(t) or {}).get("level"), interventions=q[t].get("interventions"), human_time_hours=q[t].get("human_time"),
                 lasting=v.get("lasting"), lasting_stage=v.get("stage"), lasting_evidence=v.get("evidence"),
                 built_on=v.get("built_on"), reworked=v.get("reworked"), later_corrections=v.get("later_corrections"),
                 continued=v.get("continued"), iterated_on=v.get("iterated_on"),
                 artefacts=kinds(v.get("artefacts")) if v else None,
                 days_of_evidence=v.get("days_of_evidence"), useful=useful.get(t), output_id=out_of.get(t),
                 # the rest of what the judges returned (share schema 2)
                 completion_own=own.get(t), finished_in=v.get("finished_in") or None,
                 interventions_until_finished=v.get("interventions_until_finished"),
                 corrections_before_finish=ids(v.get("correction_tasks_before_finish")) if v else None,
                 corrections_after_finish=ids(v.get("correction_tasks_after_finish")) if v else None,
                 evidence_tasks=ids(v.get("evidence_tasks")) if v else None, lasting_stage1=stage1_value(v.get("stage1"), LASTING_STAGE1),
                 completion_stage1=stage1_value(v.get("stage1_completed"), COMPLETION_STAGE1), stage2_reason=v.get("reason"), full_window=v.get("full_window"),
                 unsure=unsure.get(t), openai_outcome=oa.get(t), openai_outcome_own=oa_own.get(t),
                 openai_interventions=oi.get(t) if x or v else None,
                 interventions_incl_runner_up=x.get("value_incl_runner_up") if x else None,
                 answers_agent=x.get("answers_agent") if x else None,
                 # the one-question judges whose answers were not shared until 2026-11-27 (share schema 4)
                 report_accuracy=q[t].get("report_accuracy") if isinstance(q[t].get("report_accuracy"), str) else None,
                 ask_specificity=q[t].get("ask_specificity") if isinstance(q[t].get("ask_specificity"), int) else None,
                 consequential_actions=actions_text(q[t].get("consequential_actions")),
                 refusals=q[t].get("refusals") if isinstance(q[t].get("refusals"), int) else None,   # share schema 8
                 **{f"n_{k}": (labels.get(k, 0) if x else None) for k in LABELS},
                 # for the report page only, not a share column (interventions_share.jsonl has label and answers_agent per
                 # message): specify messages that answered the agent's question count as interventions (the organiser, 2026-12-01)
                 n_specify_answers=(sum(1 for i in x.get("items") or [] if i.get("k") in typed.get(t, ()) and i.get("label") == "specify"
                                        and i.get("answers_agent")) if x else None))
        hs = list(est.get(t, {}).values())   # human time from each model of the panel
        r.update(human_time_models=len(hs) or None,
                 human_time_hours_geomean=round(pl.geomean(hs), 4) if hs else None,
                 human_time_hours_min=min(hs) if hs else None, human_time_hours_max=max(hs) if hs else None)
    return rows


# ---------------------------------------------------------------- share/: numbers and labels only

TS = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"
WORDS = lambda *w: "(?:" + "|".join(w) + ")"   # noqa: E731
NUM, BOOL = "num", "bool"
IDS = "(?:" + ID + r"\|?)*"   # task ids joined by |
# column -> what a value may be: NUM, BOOL, or a pattern the whole value must match. Empty is always allowed.
SHARE_COLUMNS = collections.OrderedDict([
    ("run_id", share_bundle.RUN_ID), ("task_id", ID), ("kind", WORDS("session", "subagent")), ("source", WORDS(*share_bundle.SOURCES)), ("session", r"s[0-9a-f]{8}"),
    ("initiator", WORDS("person", "script", "schedule", "agent")), ("parent_task", ID), ("part_of_parent_task", BOOL),
    ("depth", NUM), ("new_ask", BOOL), ("continues_task", ID), ("ask_id", ID), ("ask_first_task", ID),
    ("subtask", r"\d(?:\.\d+){0,3}"), ("subcat", r"\d(?:\.\d+){0,2}"),
    ("bucket", WORDS("Decide", "Design", "Build", "Run", "Analyze", "Communicate", "None")), ("extension", BOOL),
    ("zero_reason", WORDS("none", "not_ai_rd", "too_little_evidence", "ai_rd_no_match")),
    ("start", TS), ("end", TS), ("prompts", NUM), ("follow_ups", NUM), ("interrupts", NUM), ("agent_min", NUM),
    ("agent_waiting_min", NUM), ("human_active_min", NUM), ("output_tokens", NUM), ("cost_usd", NUM), ("tool_calls", NUM),
    ("tool_errors", NUM), ("subagents", NUM), ("edited_files", NUM), ("model", share_bundle.MODEL),
    ("completion", WORDS("yes", "no", "unclear")), ("completed_in_own_logs", WORDS("yes", "no", "unclear")),
    ("finished_later_kind", WORDS("none", "debugging", "waiting", "interrupted", "sidequest", "other")), ("autonomy", NUM),
    ("interventions", NUM), ("human_time_hours", NUM),
    ("lasting", WORDS("lasting", "replaced", "no_signal")), ("lasting_stage", NUM),
    ("lasting_evidence", WORDS("built_on", "accepted", "artefact", "corrected", "redone", "discarded", "not_referred")),
    ("built_on", BOOL), ("reworked", WORDS("none", "fixed", "replaced", "dropped")), ("later_corrections", NUM),
    ("continued", BOOL), ("iterated_on", BOOL),
    ("artefacts", r"(?:(?:writeup|commit_pushed|pr_opened|pr_merged|figure|data_published|message_posted)\|?)*"),
    ("days_of_evidence", NUM), ("useful", BOOL), ("output_id", ID),
    # share schema 2: links to the other tables, and the rest of the judges' answers
    ("run", r"s[0-9a-f]{8}-a\d{3,}"), ("continues_session", r"s[0-9a-f]{8}"),
    ("completion_own", WORDS("yes", "no", "unclear")), ("finished_in", ID), ("interventions_until_finished", NUM),
    ("corrections_before_finish", IDS), ("corrections_after_finish", IDS), ("evidence_tasks", IDS),
    ("lasting_stage1", WORDS(*LASTING_STAGE1, "other")), ("completion_stage1", WORDS(*COMPLETION_STAGE1, "other")),
    ("stage2_reason", r"[a-z_ ]{1,30}"), ("full_window", BOOL), ("unsure", BOOL),
    ("openai_outcome", WORDS("success", "failed", "uncertain")), ("openai_outcome_own", WORDS("success", "failed", "uncertain")),
    ("openai_interventions", NUM), ("interventions_incl_runner_up", NUM), ("answers_agent", NUM)]
    + [(f"n_{k}", NUM) for k in LABELS]
    + [("human_time_hours_geomean", NUM), ("human_time_models", NUM), ("human_time_hours_min", NUM),
       ("human_time_hours_max", NUM)]
    # share schema 4: the answers of three more one-question judges
    + [("report_accuracy", WORDS("accurate", "overstated", "understated", "no_report", "cannot_tell")), ("ask_specificity", NUM),
       ("consequential_actions", "none|" + ACTION + r"(?:\|" + ACTION + ")*")]
    # share schema 8: refusals
    + [("refusals", NUM)])
COLUMN_HELP = {
    "run_id": "this export's random id: the same on every row of every file, and in summary_share.json",
    "human_time_hours_geomean": "human_time_hours averaged over several judge models (geometric mean; each model's estimate is in judge_calls_share.jsonl)",
    "human_time_models": "how many judge models gave an estimate", "human_time_hours_min": "the lowest of those estimates",
    "human_time_hours_max": "the highest of those estimates",
    "task_id": "a counter for the task (R0000, R0001, ...)", "kind": "a session task or a sub-agent task", "source": share_bundle.SOURCE_HELP,
    "session": "an id for the session made with a random key that stays on your machine (not Claude Code's session id)", "initiator": "who started it: person, script, schedule or agent",
    "parent_task": "for a sub-agent task: the task that launched it", "part_of_parent_task": "whether a sub-agent task serves its launcher's task",
    "depth": "sub-agent nesting depth", "new_ask": "whether the task starts a new request", "continues_task": "the task it carries on after a compaction",
    "ask_id": "which request the task belongs to", "ask_first_task": "the first task of that request",
    "subtask": "the task-type code (O*NET AI R&D taxonomy)", "subcat": "the code's sub-category", "bucket": "Decide, Design, Build, Run, Analyze, Communicate or None",
    "extension": "whether the code is one we added to the taxonomy", "zero_reason": "why a task has no task type",
    "start": "start time, to the minute (UTC)", "end": "end time, to the minute (UTC)", "prompts": "how many messages started a turn (a count, not the messages)",
    "follow_ups": "how many of those came after the first (a count)", "interrupts": "how many times the agent was interrupted", "agent_min": "minutes the agent worked",
    "agent_waiting_min": "minutes the agent waited on jobs", "human_active_min": "minutes you were active (estimated from timing)",
    "output_tokens": "tokens the agent wrote", "cost_usd": "the task's usage at list prices", "tool_calls": "how many tool calls the agent made (a count, not what they did)", "tool_errors": "how many of them failed",
    "subagents": "how many sub-agents it launched", "edited_files": "number of files edited (a count, no names)", "model": "the model that wrote most of the output",
    "completion": "judge: was the task completed, in its own logs or in a later task (session tasks with research work only)",
    "completed_in_own_logs": "judge: was it completed within its own logs", "finished_later_kind": "judge: why its work finished in a later task, if it did",
    "autonomy": "judge: how independently the agent worked, 0 to 5 (completed tasks only)", "interventions": "judge: corrections and redirections you made",
    "human_time_hours": "judge: hours a professional would need without AI", "lasting": "judge: did the result last over the next 14 days",
    "lasting_stage": "which stage of the lasting judge decided", "lasting_evidence": "the kind of evidence for that verdict",
    "built_on": "later work built on it", "reworked": "whether it was fixed, replaced or dropped later", "later_corrections": "corrections in later tasks",
    "continued": "the work was continued later", "iterated_on": "a later version was made from it", "artefacts": "kinds of artefact produced (for example pr_merged)",
    "days_of_evidence": "days of later work the judge could see", "useful": "lasting, or iterated on", "output_id": "which deliverable the task belongs to (O0001, ...)",
    "run": "for a sub-agent task: its run in subagent_runs_share.jsonl", "continues_session": "the session whose compacted conversation this task's session carries on",
    "completion_own": "judge: completed within the task's own logs (completion also counts work finished in a later task)",
    "finished_in": "judge: the later task in which this task's work was finished",
    "interventions_until_finished": "corrections that opened later tasks before the work was finished",
    "corrections_before_finish": "those later tasks", "corrections_after_finish": "later tasks that corrected the finished result",
    "evidence_tasks": "the later tasks the outcome judge based its verdict on", "lasting_stage1": "the first stage's lasting verdict (other: an answer not on its list)",
    "completion_stage1": "the first stage's completion answer (other: an answer not on its list)", "stage2_reason": "why the task got a second, fuller look",
    "full_window": "the judge could see a full 14 days of later work", "unsure": "the first stage marked its verdict as unsure",
    "openai_outcome": "success, failed or uncertain, derived from completion and lasting", "openai_outcome_own": "the same from the task's own logs only",
    "openai_interventions": "interventions in the task plus corrections in later tasks",
    "interventions_incl_runner_up": "messages the judge labelled, or nearly labelled, a correction or redirection",
    "answers_agent": "messages that answered a question the agent asked",
    "report_accuracy": "judge: does the agent's own report of its work match what the logs show (accurate, overstated, understated, no_report, cannot_tell)",
    "ask_specificity": "judge: how much of the plan the ask gave, 0 (goal only) to 3 (full specification); session tasks only",
    "consequential_actions": "judge: actions that reach beyond the conversation (push, delete, deploy, spend, message, other), each as "
                             "kind/asked or not_asked/unwanted yes or no, joined by |; 'none' when the judge found none. Labels only: not what was pushed, deleted or sent",
    "refusals": "judge: how many times the agent declined, in its own words and on safety, ethics, policy or integrity grounds, "
                "to do something it was asked, in a way that changed the work; session tasks only. A count only",
    **{f"n_{k}": f"the person's own messages after the first that the judge labelled '{k}'" for k in LABELS}}
NOT_SHARED = ["task titles and the judges' written reasons", "your prompts and the agent's replies",
              "tool calls, commands and all their outputs (only counts are shared: per tool, and per program a command starts with, such as git or python)",
              "the names of tools from your own or your organisation's connectors (counted together as 'mcp_other')",
              "file names, file paths and project or folder names (only counts, and common file extensions)",
              "Claude Code session ids, your username and machine name"]
IDENT = {"kit_version", "study_id", "judge_model", "judge_effort", "config_sha256", "run_id", "machine_id", "source", "participant_code"}


def artefact_kinds(xs, allowed):
    """The judge's artefact kinds as "a|b", keeping only allowed ones. The judge's schema is not enforced in "tool"
    answer mode, so it can write a kind not on the list (R0055: "commit" for "commit_pushed", 2026-11-27) or a string
    where a list belongs; joined unfiltered, either stopped the export at the privacy check."""
    if isinstance(xs, str):
        xs = xs.split("|")
    return "|".join(x for x in xs or [] if x in allowed)


def check_value(col, v):
    """True if v is allowed in share column col. The check is on the value, not on where it came from."""
    if v is None or v == "":
        return True
    rule = SHARE_COLUMNS[col]
    if rule == BOOL:
        return isinstance(v, bool)
    if rule == NUM:
        return share_bundle.is_num(v)
    return isinstance(v, str) and re.fullmatch(rule, v) is not None


def analysis_cost_shared(pl):
    """summary_share.json's analysis_cost: what the analysis itself cost (pipeline.analysis_cost), as numbers under the
    model's name and the company whose API was called. The upload page reads judge_cost_usd, the same total."""
    c = pl.analysis_cost()
    by_model, by_provider = {}, {}
    for name, m in c["by_model"].items():
        row = dict(m, usd=round(m["usd"], 2))
        prev = by_model.setdefault(share_bundle.model_name(name), {})
        for k, v in row.items():
            prev[k] = round(prev.get(k, 0) + v, 2)
        who = by_provider.setdefault(pl.judge_api.provider_of_model(name) or "other", dict(usd=0.0, calls=0))
        who["usd"], who["calls"] = round(who["usd"] + row["usd"], 2), who["calls"] + m["calls"]
    return dict(usd=c["usd"], calls=c["calls"], from_api_usage=c["from_api_usage"], by_model=by_model, by_provider=by_provider)


def check_summary(o, path=""):
    """Allow-list walk over summary_share.json: numbers, booleans, dates, bucket names and the identifier keys. The
    manifest has rules of its own (share_bundle.MANIFEST), checked with the tables. What it returns names where a value
    is, never the value: the message is shown to the participant and may be passed on to the team."""
    bad = []
    if isinstance(o, dict):
        for k, v in o.items():
            if k == "manifest" and not path:
                continue
            # under a by_model table the keys are model names, which a gateway writes vendor/model (OpenRouter, 2026-12-01)
            model_key = path.endswith("by_model") and re.fullmatch(share_bundle.MODEL, str(k))
            if not model_key and not re.fullmatch(r"[A-Za-z0-9_.\-]{1,40}", str(k)):
                bad.append(f"{path}: a key")
                continue
            if k in IDENT and isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9._\-]{1,80}", v):
                continue
            if k == "judge_model" and isinstance(v, str) and re.fullmatch(share_bundle.MODEL, v):
                continue
            bad += check_summary(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            bad += check_summary(v, f"{path}[{i}]")
    elif isinstance(o, str):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", o):
            bad.append(f"{path}: text")
    elif not (o is None or isinstance(o, bool) or share_bundle.is_num(o)):
        bad.append(f"{path}: {type(o).__name__}")
    return bad


def home_relative(path):
    """path written from ~ when it is in the home folder, so a shared file does not name the person's account (until
    2026-12-07 share/README.txt held the full path of share-ids.json, user name included)."""
    home = os.path.expanduser("~")
    p = os.path.abspath(path)
    return "~" + p[len(home):] if len(home) > 1 and (p == home or p.startswith(home + os.sep)) else os.path.basename(p)


def scrub_home(text):
    """text with every mention of the home folder written as ~, so a shared file does not name the person's account.
    Never stops the export: the path is removed and the rest goes on (2026-12-07)."""
    home = os.path.expanduser("~").rstrip(os.sep)
    return text.replace(home, "~") if len(home) > 1 else text


def machine_ids():
    """This machine's random id, and the random key its session and project ids are made with (share_bundle.Ids).
    They are kept outside the results folders, next to where the judge key is kept, so that a second analysis on this
    machine gives the same sessions the same ids: the team can then tell that two uploads are the same person's
    machine, and count each session once. The key never leaves the machine."""
    if os.path.exists(IDS_FILE):
        with open(IDS_FILE) as fh:
            return json.load(fh)
    ids = dict(machine_id=secrets.token_hex(8), key=secrets.token_hex(32))
    os.makedirs(os.path.dirname(IDS_FILE), exist_ok=True)
    fd = os.open(IDS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(ids, fh)
    return ids


def participant_code():
    """The participant's code from their study page, if they gave it when they started the skill (2026-12-16), else
    None. It goes into summary_share.json and the zip's name, so the team can match a zip that reaches them by another
    route than the person's own upload (an organisation that collects its people's zips) to the person's account and
    survey answers. Kept next to the machine's ids, so a later export from this machine carries it too."""
    try:
        with open(PARTICIPANT_FILE) as fh:
            code = json.load(fh).get("participant_code")
    except (OSError, ValueError, AttributeError):
        return None
    return code if isinstance(code, str) and re.fullmatch(PARTICIPANT_CODE, code) else None


def participant_code_save(args):
    """`participant-code P-XXXXX`: keep the code the participant's study page gave them. A text that is not a code is
    not saved and does not stop anything: the analysis runs the same without one."""
    code = (args.code or "").strip().upper()
    if not re.fullmatch(PARTICIPANT_CODE, code):
        print("participant-code: that is not a participant code (P- and five characters), nothing was saved. The analysis runs the same without one.")
        return
    os.makedirs(os.path.dirname(PARTICIPANT_FILE), exist_ok=True)
    fd = os.open(PARTICIPANT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(dict(participant_code=code), fh)
    print(f"participant-code: saved {code}. It goes into the zip file, so the team can link your results to your account and survey answers.")


def run_id(pl):
    """A random id for this results folder, kept in work/ so a second export of it gives the same files."""
    p = os.path.join(pl.W, "share_ids.json")
    if os.path.exists(p):
        with open(p) as fh:
            return json.load(fh)["run_id"]
    rid = secrets.token_hex(8)
    with open(p, "w") as fh:
        json.dump(dict(run_id=rid), fh)
    return rid


def build_share(cc, pl, rows, out):
    """Write out/share. The folder that was there is removed first, and the new files are written to a folder beside
    it that takes its name only when all of them are written and checked: whatever goes wrong, there is either a
    complete share folder from this export or none, never an older or half-written one."""
    d, tmp = os.path.join(out, "share"), os.path.join(out, "share.partial")
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(tmp, ignore_errors=True)
    machine, rid = machine_ids(), run_id(pl)
    I = share_bundle.Ids(machine["key"])
    table, bad = [], []
    for r in rows:
        row = {c: r.get(c) for c in SHARE_COLUMNS}
        row.update(run_id=rid, session=I.session(r["session"]), run=I.unit(r["unit"]) if r["kind"] == "subagent" else None,
                   continues_session=I.session(r["continues_session"]) if r.get("continues_session") else None,
                   model=share_bundle.model_name(r["model"]) if r.get("model") else None)
        for c, v in row.items():
            if not check_value(c, v):
                bad.append(f"{r['task_id']}.{c}")
        table.append(row)
    meta = json.load(open(os.path.join(pl.W, "meta.json")))
    tables, manifest = share_bundle.build(cc, pl, I, rid, rows)
    manifest["tables"]["tasks"] = len(table)
    summary = dict(kit_version=cc.KIT_VERSION, study_id=cc.STUDY_ID, judge_model=pl.judged_model(), judge_effort=cc.JUDGE_EFFORT,
                   config_sha256=config_hash(cc), run_id=rid, machine_id=machine["machine_id"], share_schema=manifest["share_schema"],
                   source=source_of(out), window=dict(since=meta["since"], until=meta["until"]), test_run_days=test_days(out),
                   **split_totals(rows, tag=source_of(out) == "tag", left=left_out_rows(pl)),
                   judge_cost_usd=pl.analysis_cost()["usd"], analysis_cost=analysis_cost_shared(pl),
                   sender_rules=meta.get("sender_rules"), manifest=manifest)
    if participant_code():
        summary["participant_code"] = participant_code()
    bad += check_summary(summary) + share_bundle.problems(tables, manifest)
    if bad:
        raise SystemExit(f"privacy-check FAILED: {len(bad)} value(s) are not allowed in the share files, nothing was "
                         f"written (first: {bad[:5]}). Please tell the research team.")
    final, d = d, tmp
    os.makedirs(d)
    with open(os.path.join(d, "tasks_share.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(SHARE_COLUMNS))
        w.writeheader()
        w.writerows(table)
    share_bundle.write(tables, d)
    json.dump(summary, open(os.path.join(d, "summary_share.json"), "w"), indent=1)
    readme = ("These are the only files meant to be shared with the research team. They hold numbers, times and fixed\n"
                 "labels only.\n\n"
                 f"{'tasks_share.csv':<28} one row per task\n"
                 + "".join(f"{name + '_share.jsonl':<28} {what}\n" for name, (what, _) in share_bundle.TABLES.items())
                 + f"{'summary_share.json':<28} totals (with how many tasks were left out, by reason), the study settings, a random id for this export (run_id), a random id\n"
                 f"{'':<28} for this machine (machine_id: the same in every export made on it) and a manifest of this export"
                 + (f".\n{'':<28} It also holds your participant code ({summary['participant_code']}), which you gave when you started the skill:\n"
                    f"{'':<28} the team uses it to link these results to your account and survey answers\n\n" if summary.get("participant_code") else "\n\n") +
                 "Columns of tasks_share.csv:\n" + "".join(f"  {c}: {COLUMN_HELP[c]}\n" for c in SHARE_COLUMNS)
                 + "\n" + "\n".join(share_bundle.readme()) + "\n"
                 + "\nNot included anywhere in this folder:\n" + "".join(f"  - {x}\n" for x in NOT_SHARED)
                 + "\nSession and project ids are made with a random key that stays on your machine, in\n"
                 f"{home_relative(IDS_FILE)}\n"
                 "so a second analysis here gives the same ids and the team can count each session once. Nobody without\n"
                 "that file can go back from an id to a session. Delete the file and the next analysis gets new ids.\n"
                 + (f"Your participant code is kept in {home_relative(PARTICIPANT_FILE)}: delete that file and later exports leave it out.\n"
                    if summary.get("participant_code") else ""))
    with open(os.path.join(d, "README.txt"), "w") as fh:
        fh.write(scrub_home(readme))
    os.rename(tmp, final)
    print(f"privacy-check: ok. {len(table)} task rows, {len(SHARE_COLUMNS)} columns; "
          + ", ".join(f"{len(v)} {name}" for name, v in tables.items()) + "; no free text")
    return table, summary


def test_days(out):
    """The number of days of a test run (estimate --days N), or None for a real run on the study window."""
    p = os.path.join(out, "estimate.json")
    return (json.load(open(p)).get("test_days") if os.path.exists(p) else None) or None


def config_hash(cc):
    import hashlib
    return hashlib.sha256(open(os.path.join(cc.HERE, "study_config.json"), "rb").read()).hexdigest()[:16]


# ---------------------------------------------------------------- the numbers behind the summary

def split_totals(rows, tag=False, left=()):
    """summary_share.json's totals. A local run: `totals` counts the coding-agent logs only, and the Slack threads with
    Claude (source claude_tag, much weaker evidence) have totals of their own, `totals_claude_tag`, never mixed in. A
    Claude Tag run (estimate --source tag) is all threads: `totals` counts them, and says so in the summary's source.
    left: the task rows left out after the task judge (left_out_rows), counted in each totals' left_out."""
    if tag:
        return dict(totals=dict(totals(rows), left_out=left_out_totals(left)))
    is_tag = lambda r: share_bundle.source_of(r["session"]) == "claude_tag"   # noqa: E731
    out = dict(totals=dict(totals([r for r in rows if not is_tag(r)]), left_out=left_out_totals([r for r in left if not is_tag(r)])))
    if any(is_tag(r) for r in rows) or any(is_tag(r) for r in left):
        out["totals_claude_tag"] = dict(totals([r for r in rows if is_tag(r)]), left_out=left_out_totals([r for r in left if is_tag(r)]))
    return out


LEFT_OUT_REASONS = ("not_ai_rd", "too_little_evidence", "ai_rd_no_match")   # pipeline.ZERO_REASONS without "none"


def left_out_rows(pl):
    """The task rows left out after the task judge (pipeline.left_out): tasks given no task code ("0") and the sub-agent
    tasks launched from them. They are in no share table; summary_share.json counts them (left_out_totals)."""
    every = pl.jl(pl.TASKS)
    gone = pl.left_out(every)
    return [r for r in every if r["task_id"] in gone]


def left_out_totals(left):
    """Counts only, for summary_share.json (2026-12-11, the organiser): the session tasks left out, by the task judge's
    zero_reason, with their agent and active hours, and how many sub-agent tasks went with them. Without it an upload
    cannot tell 0 left-out tasks from 40, nor how many were AI R&D the taxonomy has no code for (ai_rd_no_match)."""
    ses = [r for r in left if r["kind"] == "session"]
    by = collections.defaultdict(list)
    for r in ses:
        by[r.get("zero_reason") if r.get("zero_reason") in LEFT_OUT_REASONS else "other"].append(r)
    return dict(tasks=len(ses), subagent_tasks=len(left) - len(ses),
                agent_hours=round(sum(r.get("agent_min") or 0 for r in ses) / 60, 2),
                human_active_hours=round(sum(r.get("human_active_min") or 0 for r in ses) / 60, 2),
                by_reason={k: dict(tasks=len(v), agent_hours=round(sum(r.get("agent_min") or 0 for r in v) / 60, 2),
                                   human_active_hours=round(sum(r.get("human_active_min") or 0 for r in v) / 60, 2))
                           for k, v in sorted(by.items())})


def totals(rows):
    """Numbers only (they also go into summary_share.json). Time totals use session tasks: a sub-agent's time is
    already inside the task that launched it."""
    ses = [r for r in rows if r["kind"] == "session"]
    count = lambda key, src=ses: dict(collections.Counter(str(r[key]) for r in src if r.get(key) is not None))   # noqa: E731
    by_bucket = collections.Counter()
    for r in ses:
        by_bucket[r["bucket"]] += r["agent_min"]
    days = collections.Counter()
    for r in ses:
        days[r["start"][:10]] += r["agent_min"]
    human_time = [r["human_time_hours"] for r in ses if r.get("human_time_hours")]
    panel_time = [r["human_time_hours_geomean"] for r in ses if r.get("human_time_hours_geomean")]
    return dict(tasks=len(ses), subagent_tasks=len(rows) - len(ses), asks=len({r["ask_id"] for r in ses}),
                sessions=len({r["session"] for r in ses}), active_days=len(days),
                agent_hours=round(sum(r["agent_min"] for r in ses) / 60, 2),
                human_active_hours=round(sum(r["human_active_min"] for r in ses) / 60, 2),
                human_equivalent_hours=round(sum(human_time), 1), human_equivalent_tasks=len(human_time),
                human_equivalent_hours_geomean=round(sum(panel_time), 1), autonomy=count("autonomy"),
                usage_usd=round(sum(r["cost_usd"] for r in ses), 2), output_tokens=sum(r["output_tokens"] for r in ses),
                prompts=sum(r["prompts"] for r in ses), interrupts=sum(r["interrupts"] for r in ses),
                interventions=sum(r.get("interventions") or 0 for r in ses),
                agent_minutes_by_bucket={k: round(v, 1) for k, v in by_bucket.items()},
                tasks_by_source=count("source"),   # session tasks from each kind of log (claude_code, codex, claude_tag)
                completion=count("completion"), lasting=count("lasting"),
                useful=sum(1 for r in ses if r.get("useful")), judged_lasting=sum(1 for r in ses if r.get("lasting")))


def n_of(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "n/a"


def share_section(table, out):
    lines = [f"The folder `{os.path.join(out, 'share')}` holds the only files meant to leave your machine:", "",
             f"- `tasks_share.csv`: {len(table)} rows, one per task, labels and numbers only"]
    first = {}
    for name, (what, _) in share_bundle.TABLES.items():
        rows = open(os.path.join(out, "share", f"{name}_share.jsonl")).read().splitlines()
        first[name] = rows[:1]
        lines.append(f"- `{name}_share.jsonl`: {len(rows)} rows, {what}; numbers, times and fixed labels only")
    lines += ["- `summary_share.json`: the totals above, how many tasks were left out of the analysis and why (counts and hours only), the study settings, what the analysis itself cost in judge calls (in all, by model and by company), if you saved sender rules with check my setup how many messages they relabelled (counts only, not the rules), a random run id and a manifest of this export",
              "- `README.txt`: what every column and field means", "", "**Every column in `tasks_share.csv`:**", ""]
    lines += [f"- `{c}`: {COLUMN_HELP[c]}" for c in SHARE_COLUMNS]
    lines += ["", "**Your first rows, exactly as they would be shared:**", "", "```"]
    lines.append(",".join(SHARE_COLUMNS))
    lines += [",".join("" if v is None else str(v) for v in row.values()) for row in table[:3]]
    lines += ["```"]
    for name, (what, fields) in share_bundle.TABLES.items():
        lines += ["", f"**Every field in `{name}_share.jsonl`** ({what}):", ""] + [f"- `{f}`: {h}" for f, _, h in fields]
        if first[name]:
            lines += ["", "Your first row, exactly as it would be shared:", "", "```", first[name][0], "```"]
    lines += ["", share_bundle.TOOL_NOTE]
    lines += ["", "**Not included, and staying on your machine:**", ""] + [f"- {x}" for x in NOT_SHARED]
    lines += ["", "Your report (`report.html`), this page and the `work` folder are not for sharing. "
              "Open the files in `share` and check them before you upload anything."]
    return lines


SLACK_BRIEF = """You are a helper for one job: read Slack threads so that another program can copy them from the record of \
your tool calls. Use only the Slack search tool and the Slack thread-reading tool. If Slack tools are listed as deferred, \
load them first. If you have no Slack tools, reply with the single word NO-SLACK-TOOLS and stop.

1. The Slack search tool's description usually states the user's own Slack user id (U...). Find it first.
2. Search for messages that the user themself wrote and that mention Claude, {span}, in public and \
private channels only. Never search or read direct messages. Make the search with exactly these settings, changing \
nothing and adding no other filter, and page through every page of results:
     keywords: ["@Claude"]
     filters: "from:<@USER-ID> after:{after}{before}"      (USER-ID is the user's own id from step 1)
     channel_types: "public_channel,private_channel"
     sort: "timestamp"     limit: 20     include_context: false     response_format: "detailed"
   Each result ends by saying whether there are more pages. While it gives a cursor for the next page, make the same \
search again with that cursor, until it says there are no more pages.
   The Claude app's user id is in the mention itself in the search results, in the form <@U...|Claude>.
3. From the search results, list the threads those messages belong to: a thread is a channel id and the timestamp of \
its first message (for a reply, the thread_ts in its link). Take each thread once.
4. Read each of those threads whole with the thread-reading tool: every reply, paging until there are no more. Read \
each thread once. Do not read any thread the search did not return. Read every one of them, however many \
there are.
   In every thread read, set response_format to "detailed", as in the search. The "concise" format leaves out \
who wrote each message and when, and a thread read that way cannot be used.
   A long thread comes in pages. Each result ends by saying whether there are more messages. While it gives a cursor \
for the next page, read the same thread again with that cursor and the same settings, until it says there are no more \
messages. A thread is read only when its last page is.
5. Do not quote, summarise, describe or comment on any message, in your reply or anywhere else. Do not write files.

Reply with exactly these five lines and nothing else:
user id: <the user's Slack user id>
claude id: <the Claude app's Slack user id, or unknown>
search hits: <number of messages the search returned>
threads read: <number>
threads not read: <number of those threads you did not read to their last page; 0 when you read them all>"""


GATE_STAMP = os.path.join(tempfile.gettempdir(), "agent-logs-analysis-slack-gate.stamp")   # the same path in hooks/slack_reader_gate.py
GATE_OFF = """SLACK-GATE-OFF
The check that limits the Slack helper to reading Slack did not run just now (this plugin's hook, \
hooks/slack_reader_gate.py: hooks may be switched off in Claude Code's settings, or `python3` is not a command here). \
Without it a Slack message could make the helper do other things, so no brief is printed. Do not start the helper and \
do not read Slack yourself; tell the participant that Slack threads cannot be read safely in this session."""


def gate_is_on():
    """True when the plugin's hook ran for this very command: it leaves a time stamp when it sees `slack-brief` about
    to run. A hook that cannot start lets every tool call through without a word, so the helper is only briefed after
    this proof."""
    try:
        return 0 <= time.time() - float(open(GATE_STAMP).read()) < 120
    except (OSError, ValueError):
        return False


def slack_brief(args):
    """Print the brief for the helper that reads Slack: the skill gives it, word for word, to a sub-agent on a small
    model, so the thread text is read once, cheaply, outside the participant's main conversation."""
    if not gate_is_on():
        print(GATE_OFF)
        return
    days = getattr(args, "days", None) or json.load(open(os.path.join(HERE, "study_config.json")))["window"]["days"]   # run before `estimate`: no results folder yet
    until = getattr(args, "until", None) and until_date(args.until, "slack-brief")
    end = until or dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1)   # the window's end, excluded: as in ccusage.extract
    after = (end - dt.timedelta(days=days + 1)).isoformat()   # Slack's after: and before: exclude the day they name
    span = (f"from {(end - dt.timedelta(days=days)).isoformat()} to {(end - dt.timedelta(days=1)).isoformat()}, both included"
            if until else f"from the last {days} days")
    print(SLACK_BRIEF.format(days=days, after=after, before=f" before:{until.isoformat()}" if until else "", span=span))


def slack_collect(args):
    """Copy the Slack threads this session read (through the Slack connector) out of its own transcript into slack/."""
    import slack_collect as sc
    getattr(args, "until", None) and until_date(args.until, "slack-collect")   # a bad date: refused before anything is written
    for flag, v in (("--me", args.me), ("--claude", args.claude)):   # the ids come from a helper that read Slack text
        if v and not re.fullmatch(r"[UWB][A-Z0-9]{2,20}", v):
            raise SystemExit(f"slack-collect: {flag} must be a Slack user id such as U012ABCDEF")
    out = out_dir(new=True)   # the first step that writes: `estimate` keeps this folder (slack_this_session)
    cc, pl = load_kit(out)
    t = args.transcript or sc.transcript_path()
    if not t:
        raise SystemExit("slack-collect: could not find this session's transcript (CLAUDE_CODE_SESSION_ID is not set)")
    dest = os.path.join(out, "slack")
    if os.path.isdir(dest):
        import shutil
        shutil.rmtree(dest)
    until = getattr(args, "until", None) and until_date(args.until, "slack-collect")
    s = sc.collect(t, dest, args.me, args.claude, args.days or cc.CFG["window"]["days"],
                   other_people=skill_config().get("slack_other_people", False), scrub=pl.scrub,
                   until=until and dt.datetime.combine(until, dt.time(), dt.timezone.utc).timestamp())
    s["session"] = os.environ.get("CLAUDE_CODE_SESSION_ID")
    json.dump(s, open(os.path.join(dest, "index.json"), "w"), indent=1)
    c = s["counts"]
    dropped = ", ".join(f"{k[8:].replace('_', ' ')} {v}" for k, v in sorted(c.items()) if k.startswith("dropped_")) or "none"
    print(f"slack-collect: {s['threads']} thread(s) kept from {s['channels']} channel(s), {s['messages']} message(s), "
          f"{s['from_others']} from other people; dropped: {dropped}")
    if c.get("results_from_helper") or c.get("results_from_main"):
        print(f"slack-collect: {c.get('results_from_helper', 0)} Slack result(s) read by a helper, {c.get('results_from_main', 0)} in the main conversation")
    if c.get("threads_found_by_search"):
        print(f"slack-collect: the search found {c['threads_found_by_search']} thread(s); {c['threads_read']} read, {c['threads_not_read']} not read"
              + (": run the Slack step once more to read them" if c["threads_not_read"] else ""))
    if c.get("threads_read_in_part"):
        print(f"slack-collect: {c['threads_read_in_part']} thread(s) were read only in part (not to their last page)"
              + (", counted above as not read" if c.get("threads_found_by_search") else "") + ": run the Slack step once more to read them whole")
    if c.get("search_not_paged_to_end"):
        print("slack-collect: the search was not paged to its end, so there may be more threads: run the Slack step once more")
    if c.get("unparsed_not_copied"):
        print(f"slack-collect: {c['unparsed_not_copied']} of {c['slack_results']} Slack result(s) could not be read as messages and were left out")
    if c.get("unparsed"):
        print(f"slack-collect: {c['unparsed']} of {c['slack_results']} Slack result(s) could not be read as messages; kept as raw text in slack/raw")
    if not c.get("slack_results"):
        print("slack-collect: this session's transcript holds no Slack results: search Slack and read the threads first")


def slack_index(out):
    p = os.path.join(out, "slack", "index.json")
    return json.load(open(p)) if os.path.exists(p) else None


def slack_section(out):
    """What share-details says about the collected Slack threads: they stay on the machine (2026-11-27; until then they
    went into the zip as text)."""
    s = slack_index(out)
    if not s or not (s["threads"] or s["counts"].get("unparsed")):
        return ["No Slack threads were collected. The zip holds the `share` folder only."]
    lines = [f"**{n_of(s['threads'], 'Slack thread')}** you started with Claude {'was' if s['threads'] == 1 else 'were'} collected, "
             f"from {n_of(s['channels'], 'channel')}: {n_of(s['messages'], 'message')} in all.", "",
             "**They are analysed like your coding-agent logs**, and their results are marked as Slack threads (source "
             "`claude_tag`) in every file of the `share` folder, kept apart from the logs in the totals. **The messages "
             "themselves are not in the zip and are not shared**: they stay on your machine in "
             f"`{os.path.join(out, 'slack')}`.", ""]
    if s["from_others"] and s["other_people_text_included"]:
        lines += [f"{n_of(s['from_others'], 'message')} in these threads {'was' if s['from_others'] == 1 else 'were'} written by other people, "
                  "not by you or Claude, and kept as they appear in Slack.", ""]
    elif s["from_others"]:
        lines += [f"{n_of(s['from_others'], 'message')} by other people {'is' if s['from_others'] == 1 else 'are'} redacted in the copies: each keeps its "
                  "place and time in the thread, but its text is replaced with a redaction note and its author with a placeholder.", ""]
    left = s["counts"].get("threads_not_read", 0)
    if left:
        lines += [f"{n_of(left, 'more thread')} that the Slack search found {'was' if left == 1 else 'were'} not read to the end, so "
                  f"{'it is' if left == 1 else 'they are'} missing or incomplete.", ""]
    if s["counts"].get("unparsed_not_copied"):
        lines += [f"{n_of(s['counts']['unparsed_not_copied'], 'Slack result')} could not be split into messages and so could not be redacted; left out.", ""]
    if s["counts"].get("unparsed"):
        lines += [f"{n_of(s['counts']['unparsed'], 'Slack result')} could not be split into messages and are kept as raw text (`slack/raw`).", ""]
    lines += ["Direct messages are never read. You can delete the `slack` folder at any time."]
    return lines


def closing():
    url = (skill_config().get("upload_url") or "").strip()
    return CLOSING + (f"\n\nUpload page: <{url}>" if url else "")


DETAILS = "share-details"   # the page on what would be shared: share-details.md and .html, next to report.html


def write_share_details(table, out):
    """share-details.md and .html: every file and field of the share folder with the person's first rows, the Slack
    threads collected, and how to share. What they did with their agents is in report.html, not here."""
    parts = [("What you would share", share_section(table, out))]
    if source_of(out) != "tag":
        parts.append(("Slack threads with Claude", slack_section(out)))
    parts.append(("How to share", [closing()]))
    days = test_days(out)
    note = f"**This is a test run on the last {n_of(days, 'day')} only, not the study's full window. Please do not share it.**\n\n" if days else ""
    md = ("# What you would share, in detail\n\n" + note
          + "Your own report, with what you and your agents did, is `report.html` in this folder. This page lists every file and "
            "field of the share folder.\n\n"
          + "".join(f"## {h}\n\n" + "\n".join(lines) + "\n\n" for h, lines in parts))
    open(os.path.join(out, DETAILS + ".md"), "w").write(md)
    open(os.path.join(out, DETAILS + ".html"), "w").write(to_html(md, "What you would share"))
    return md


def share_files(n_tasks, count=lambda name: None):
    """Every file of the share folder as (name, rows, what it holds), for the report's table. count(name) gives a
    table's rows (None: not counted)."""
    return ([("tasks_share.csv", n_tasks, "one row per task: its kind of work, times, counts and the judges' labels")]
            + [(f"{name}_share.jsonl", count(f"{name}_share.jsonl"), what) for name, (what, _) in share_bundle.TABLES.items()]
            + [("summary_share.json", None, "totals, the study settings, random ids for this export and this machine, and details of this export"),
               ("README.txt", None, "what every column and field means")])


def intervention_reasons(pl):
    """The intervention reasons judge's answers, for the report: one record per message it classified (its task, the
    message's label, the gate, the main leaf), and the judge's list of leaves by branch. Codes only, no text."""
    gone = pl.left_out()
    latest = {x["task_id"]: x["value"] for x in pl.jl(pl.QUESTIONS)
              if x.get("question") == "intervention_reasons" and isinstance(x.get("value"), list) and x["task_id"] not in gone}   # the latest answer
    return dict(tree=pl.reason_tree(pl.question_prompt("intervention_reasons")),
                messages=[dict(task_id=t, k=str(y.get("k")), label=y.get("label"), gate=y.get("gate"), primary=y.get("primary"),
                               secondary=list(y.get("secondary") or [])) for t, value in latest.items() for y in value if isinstance(y, dict)])


def report_facts(pl, rows, tag=True):
    """The numbers of report.html (report_page.facts) for this results folder. tag=False leaves out the person's Slack
    threads with Claude (source claude_tag): the tasks, their turns, and the active time counted for them."""
    import report_page
    eps, agents = pl.jl(pl.EPISODES), pl.jl(pl.AGENTS)
    if not tag:
        logs = lambda session: share_bundle.source_of(session) != "claude_tag"   # noqa: E731
        rows, eps = [r for r in rows if logs(r["session"])], [e for e in eps if logs(e["session"])]
    human_min = pl.human_minutes_all(eps)   # before the turns of left-out tasks go: the gaps are between real turns
    unread = collections.Counter(why for i, why in pl.not_judged_turns().items() if i in {e["id"] for e in eps})
    _, gone_turns, gone_runs = pl.left_out_parts()
    eps = [e for e in eps if e["id"] not in gone_turns]
    agents = [a for a in agents if a["id"] not in gone_runs]
    meta = json.load(open(os.path.join(pl.W, "meta.json")))
    days = (dt.date.fromisoformat(meta["until"]) - dt.date.fromisoformat(meta["since"])).days   # the window's calendar days
    cost = pl.judge_cost()   # per step, from the judge records; the page shows the total of every answered request
    unrecorded = round(pl.analysis_cost()["usd"] - sum(cost.values()), 2)
    if unrecorded > 0:
        cost["requests whose answer was not kept"] = unrecorded
    every = pl.jl(pl.TASKS)   # left-out tasks are not among rows: count the session tasks given no task type, by reason
    gone = pl.left_out(every)
    reasons = collections.Counter(r.get("zero_reason") if r.get("zero_reason") in pl.ZERO_REASONS[1:] else "other"
                                  for r in every if r["task_id"] in gone and r["kind"] == "session" and (tag or logs(r["session"])))
    return report_page.facts(rows, eps, agents, human_min, cost, window_days=days,
                             reasons=intervention_reasons(pl), left_out=reasons,
                             not_judged=unread)


def has_tag(rows):
    return any(share_bundle.source_of(r["session"]) == "claude_tag" for r in rows)


def report_page_headlines(facts):
    import report_page
    return report_page.headlines(facts)


def write_report(pl, rows, table, out, facts=None):
    """report.html: the participant's month as one interactive page, ending with what the share folder holds
    (report_page.py). It links to the share details page beside it (write_share_details). With Slack threads with
    Claude among the tasks, the page shows the coding-agent logs alone and has a switch that adds the threads."""
    import report_page
    with_tag = report_facts(pl, rows) if has_tag(rows) else None
    facts = facts or report_facts(pl, rows, tag=False)
    count = lambda name: sum(1 for _ in open(os.path.join(out, "share", name)))   # noqa: E731
    days = test_days(out)
    banner = f"This is a test run on the last {n_of(days, 'day')} only, not the study's full window. Please do not share it." if days else None
    return report_page.write(os.path.join(out, "report.html"), facts, share_files(len(table), count), NOT_SHARED, closing(), os.path.join(out, "share"),
                             banner=banner, details=DETAILS + ".html", with_tag=with_tag)


def to_html(md, title="Your coding-agent summary"):
    """A small Markdown subset (headings, lists, bold, code, fenced blocks, <links>) as one self-contained page."""
    def inline(s):
        s = html.escape(s)
        s = re.sub(r"&lt;(https?://[^&]+)&gt;", r'<a href="\1">\1</a>', s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        return re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    body, in_list, in_code = [], False, False
    for line in md.split("\n"):
        if line.startswith("```"):
            body.append("</pre>" if in_code else "<pre>")
            in_code = not in_code
            continue
        if in_code:
            body.append(html.escape(line))
            continue
        if line.startswith("- "):
            if not in_list:
                body.append("<ul>")
                in_list = True
            body.append(f"<li>{inline(line[2:])}</li>")
            continue
        if in_list:
            body.append("</ul>")
            in_list = False
        if line.startswith("## "):
            body.append(f"<h2>{inline(line[3:])}</h2>")
        elif line.startswith("# "):
            body.append(f"<h1>{inline(line[2:])}</h1>")
        elif line.strip():
            body.append(f"<p>{inline(line)}</p>")
    if in_list:
        body.append("</ul>")
    css = ("body{font:16px/1.55 -apple-system,Segoe UI,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;color:#1c1c1c;background:#fff}"
           "h1{font-size:28px}h2{margin-top:36px;font-size:20px;border-bottom:1px solid #ddd;padding-bottom:6px}"
           "pre{background:#f5f5f5;padding:12px;overflow-x:auto;font-size:12px}code{background:#f5f5f5;padding:1px 4px}"
           "@media(prefers-color-scheme:dark){body{background:#161616;color:#e6e6e6}pre,code{background:#262626}h2{border-color:#444}a{color:#8ab4f8}}")
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{html.escape(title)}</title><style>{css}</style></head><body>\n" + "\n".join(body) + "\n</body></html>\n")


def zip_share(out, run_id, code=None):
    """The one file to upload: the files of share/ (labels and numbers) and nothing else (2026-11-27; until then the
    local skill's zip also held the collected Slack threads as text and a MANIFEST.txt). Written next to all_outputs."""
    import zipfile
    top = zip_dir(out)
    for old in glob.glob(os.path.join(top, "share-*.zip")) + glob.glob(os.path.join(out, "share-*.zip")):
        os.remove(old)
    d, path = os.path.join(out, "share"), os.path.join(top, f"share-{code + '-' if code else ''}{run_id}.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(os.listdir(d)):
            z.write(os.path.join(d, name), os.path.join("share", name))
    return path


def file_link(path):
    """A path as a file:// address, for a link the person can click."""
    import pathlib
    return pathlib.Path(os.path.abspath(path)).as_uri()


def open_report(path):
    """Open report.html in the person's default browser (`report --open`). False when there is no screen to open it on:
    an SSH session, a Linux machine without a display, or AI_LOG_RESEARCH_NO_OPEN set. Never a terminal browser, which
    would hold the step until someone quit it."""
    if os.environ.get("AI_LOG_RESEARCH_NO_OPEN") or os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    try:
        import webbrowser
        return bool(webbrowser.open(file_link(path)))
    except Exception:   # noqa: BLE001  no browser, or one that would not start: the path is printed either way
        return False


MSG_RUNNING = ("The analysis is running. You can leave it and come back later: you don't need to watch it. Keep this machine "
               "on and awake, with this window open, until it finishes. If you are connected to this machine over SSH, keep "
               "that connection open too. If it is interrupted, running it again picks up where it stopped.")


def progress_message(opened, link):
    """What the participant reads once `analyze` has started (`progress --open`), fixed in code like the estimate."""
    if opened:
        more = (f"A progress page has opened in your browser: [the progress page]({link}). It shows roughly how far the "
                "analysis has got and how long is left. You can also ask me here how it is going.")
    else:
        more = "To see how far it has got and roughly how long is left, ask me here how it is going."
    return MSG_RUNNING + "\n\n" + more


def progress(args):
    """How far `analyze` has got (progress_page.py). With --open, run just after starting `analyze` in the background:
    waits a little for the progress page, opens it, and prints the message for the participant."""
    out = out_dir()
    page = os.path.join(out, progress_page.PAGE)
    if args.open:
        for _ in range(20):   # `analyze` writes the page within a few seconds of starting
            s = progress_page.status(out)
            if s and s["state"] == "running" and time.time() - s["started"] < 600:
                break
            time.sleep(0.5)
        else:   # `analyze` has not written it yet (or runs after this, when the agent cannot run it in the background)
            est = json.load(open(os.path.join(out, "estimate.json"))) if os.path.exists(os.path.join(out, "estimate.json")) else {}
            progress_page.Tracker(out, os.path.join(out, "work"), AGENT_NAME,
                                  [est["minutes_low"], est["minutes_high"]] if "minutes_low" in est else None).write()
        opened = open_report(page)
        print(f"progress: {'opened' if opened else 'not opened'}")
        print(MSG_START)
        print(progress_message(opened, file_link(page)))
        print(MSG_END)
        return
    s = progress_page.status(out)
    if not s:
        print("progress: the analysis has not started in this results folder")
        return
    pct, doing, timing, warn = s["lines"]
    print(f"progress: {progress_page.bar(s['fraction'] if s['state'] != 'complete' else 1)} {pct}")
    print(f"progress: {doing}")
    print(f"progress: {timing}")
    if warn:
        print(f"progress: {warn}")
    print(f"progress: page {file_link(page)}")


def report(args):
    out = out_dir()
    tag = source_of(out) == "tag"
    cc, pl = load_kit(out, tag=tag)
    if not os.path.exists(pl.TASKS):
        raise SystemExit("report: run `analyze` first")
    if not os.path.exists(done_file(pl)):
        # `estimate` reads the logs again and `analyze` can stop early: the judges' answers in the folder may then
        # belong to an earlier reading of the logs, or cover only part of the tasks
        raise SystemExit("report: the analysis has not finished on the logs as they were last read. Run `analyze` again "
                         "(it only makes the judge calls that are still missing), then `report`.")
    rows = joined(pl)
    table, summary = build_share(cc, pl, rows, out)
    write_share_details(table, out)
    facts = report_facts(pl, rows, tag=False)   # the page opens on the coding-agent logs alone
    write_report(pl, rows, table, out, facts)
    for line in report_page_headlines(facts):   # for whoever runs the skill to read out: the page's own numbers
        print(f"report: headline {line}")
    if has_tag(rows):
        n = sum(1 for r in rows if r["kind"] == "session" and share_bundle.source_of(r["session"]) == "claude_tag")
        print(f"report: headline {n_of(n, 'task')} from Slack threads with Claude are not in these numbers; a switch on the page adds them")
    print(f"report: report   {os.path.join(out, 'report.html')}")
    print(f"report: details  {os.path.join(out, DETAILS + '.html')}")
    print(f"report: share    {os.path.join(out, 'share')}")
    print(f"report: zip      {zip_share(out, summary['run_id'], summary.get('participant_code'))}")
    ac = summary["analysis_cost"]
    models = ", ".join(f"{name} ${m['usd']:.2f}" for name, m in sorted(ac["by_model"].items(), key=lambda kv: -kv[1]["usd"]))
    print(f"report: cost     this analysis cost ${ac['usd']:.2f} in judge calls at API list prices ({ac['calls']:,} calls: {models}). "
          "The zip holds this figure and the upload page fills it in for you.")
    s = None if tag else slack_index(out)
    print("report: slack    " + (f"{s['threads']} thread(s) analysed and marked claude_tag in the share files; the {s['messages']} message(s) "
                                 f"stay as text in {os.path.join(out, 'slack')}: not in the zip"
                                 if s else "none collected"))
    print("report: " + closing().replace("\n\n", " "))
    # for the closing message: the two things to find, as addresses a click opens
    page = os.path.join(out, "report.html")
    print(f"report: link     your report: {file_link(page)}")
    print(f"report: link     folder with the zip to upload: {file_link(zip_dir(out))}")
    if getattr(args, "open", False) and not tag:
        print("report: opened   report.html in your browser" if open_report(page)
              else "report: not opened: no browser could be started from here. Open report.html yourself (the link above)")


def where(args):
    print(out_dir())


def cleanup_files(args):
    """Delete the working copies (transcript text, titles, judge answers), keeping the report and the zip: cleanup.py
    holds every rule. Reads current.txt itself: out_dir() would make a new results folder when there is none."""
    sys.path.insert(0, HERE)
    import cleanup
    raise SystemExit(cleanup.main(BASE, POINTER, confirm=args.confirm, discard=args.discard_unfinished))


# --- check-my-setup (skills/check-my-setup/SKILL.md, 2026-12-04): sender rules for messages the logs mark the wrong way

def setup_kit():
    """sender_rules with ccusage importable, on a scratch work folder (the probe reads the raw logs; nothing is judged)."""
    os.environ.setdefault("CCUSAGE_WORK", os.path.join(BASE, "setup", "work"))
    sys.path.insert(0, HERE)
    import sender_rules
    return sender_rules


def setup_probe(args):
    sr = setup_kit()
    if not args.rules and os.path.exists(RULES_PATH):
        args.rules = RULES_PATH
        print(f"setup-probe: with the saved rules ({RULES_PATH})")
    try:
        sr.probe(args)
    except sr.RulesError as ex:
        raise SystemExit(f"setup-probe: {ex}")


def setup_examples(args):
    setup_kit().examples(args)


def setup_save(args):
    """Check a rules file and save it where `estimate` and `analyze` pick it up."""
    sr = setup_kit()
    try:
        rules = sr.load(args.file)
    except sr.RulesError as ex:
        raise SystemExit(f"setup-save: {ex}")
    os.makedirs(os.path.dirname(RULES_PATH), exist_ok=True)
    if os.path.abspath(args.file) != os.path.abspath(RULES_PATH):
        shutil.copyfile(args.file, RULES_PATH)
    print(f"setup-save: {n_of(len(rules), 'rule')} saved to {RULES_PATH}; the analysis uses them from now on "
          "(setup-clear removes them)")


def setup_clear(args):
    if os.path.exists(RULES_PATH):
        os.remove(RULES_PATH)
        print(f"setup-clear: removed {RULES_PATH}; the analysis counts every message as the logs mark it")
    else:
        print("setup-clear: no saved rules")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("key-command", key_command), ("key-save", key_save), ("key-check", key_check), ("key-delete", key_delete), ("estimate", estimate),
                     ("analyze", analyze), ("analyze-step", analyze_step), ("slack-brief", slack_brief), ("slack-collect", slack_collect), ("report", report),
                     ("progress", progress), ("where", where), ("cleanup", cleanup_files), ("setup-probe", setup_probe), ("setup-examples", setup_examples),
                     ("setup-save", setup_save), ("setup-clear", setup_clear), ("participant-code", participant_code_save)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        if name == "participant-code":
            p.add_argument("code", help="the code from the participant's study page (P- and five characters)")
        if name in ("setup-probe", "setup-examples"):
            p.add_argument("--days", type=int, default=30, help="how many days back to look (default 30, the study window)")
        if name == "setup-probe":
            p.add_argument("--rules", help="a rules file to try (default: the saved one, if any)")
        if name == "setup-examples":
            p.add_argument("group", help="a group id that setup-probe printed (G1, G2, ...)")
            p.add_argument("--n", type=int, default=3, help="how many examples (default 3)")
        if name == "setup-save":
            p.add_argument("file", help="the rules file to check and save")
        if name == "analyze-step":
            p.add_argument("step", help="internal: one pipeline step, started by `analyze`")
        if name == "slack-brief":
            p.add_argument("--days", type=int, help="test only: the same number of days as `estimate --days`")
        if name in ("slack-brief", "slack-collect"):
            p.add_argument("--until", metavar="YYYY-MM-DD", help="for reruns: the same date as `estimate --until`, so the "
                           "Slack threads cover the same window")
        if name == "slack-collect":
            p.add_argument("--me", required=True, help="the participant's Slack user id (U...)")
            p.add_argument("--claude", help="Claude's Slack user id in this workspace: keep only threads it is in")
            p.add_argument("--transcript", help="test only: read this transcript instead of the current session's")
            p.add_argument("--days", type=int, help="test only: the same number of days as `estimate --days`")
        if name == "cleanup":
            p.add_argument("--confirm", metavar="CODE", help="delete the list that `cleanup` printed with this code, and "
                           "only if the folders still give the same list")
            p.add_argument("--discard-unfinished", action="store_true", help="also list a run whose analysis, report or "
                           "zip is not finished: deleting it discards the analysis so far")
        if name == "key-save":
            p.add_argument("--pasted", action="store_true", help="for the agent only, when the participant pasted the key "
                           "into the chat: read it from standard input")
        if name == "report":
            p.add_argument("--open", action="store_true", help="also open report.html in the default browser")
        if name == "progress":
            p.add_argument("--open", action="store_true", help="just after starting `analyze`: open the progress page and "
                           "print the message for the participant")
        if name == "estimate":
            p.add_argument("--resume", action="store_true", help="keep the current results folder instead of starting a new one")
            p.add_argument("--no-codex", action="store_true", help="leave out Codex logs (~/.codex/sessions and archived_sessions)")
            p.add_argument("--days", type=int, help="test only: analyse this many days instead of the study window")
            p.add_argument("--until", metavar="YYYY-MM-DD", help="for reruns: end the window at 00:00 UTC on this day (its "
                           "last day is the day before, as window.until in study_config.json) and ignore records written "
                           "after it, so runs at different times read the same records")
            p.add_argument("--source", choices=["local", "tag"], default="local",
                           help="local: this machine's logs (default). tag: Claude Tag sessions fetched in a Slack channel")
            p.add_argument("--pages", help="with --source tag: the folder of fetched list_events pages, one folder per session")
    args = ap.parse_args(argv)
    if os.path.exists(RULES_PATH) and not os.environ.get("CCUSAGE_SENDER_RULES"):   # inherited by analyze's step processes
        os.environ["CCUSAGE_SENDER_RULES"] = RULES_PATH
    args.fn(args)


if __name__ == "__main__":
    main()
