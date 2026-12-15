#!/usr/bin/env python3
"""The judging pipeline for one person, run locally on the output of `ccusage.py extract`.

Design and the reasons for it: DECISIONS.md ("What counts as a task", "Judges"). Prompts: judges/*.md. Taxonomy:
taxonomy_onet_ext.md (Epoch's O*NET AI R&D tasks plus our extension). In short:

- Sessions and sub-agent runs are judged by the same task judge (judges/task.md). It cuts each into tasks: a new one
  at every new ask, and within an ask where the kind of work changes substantially, so every task has one task code.
  Per task: title, task code, zero_reason (for "0"), new_ask, and for sub-agent runs whether the task serves its
  launcher's task.
- Sub-agent tasks are children of the task that launched them (work/agents.jsonl gives the links); by default they roll
  up into it.
- One-question judges (step "questions", judges/questions/*.md) then answer one question each per task, on a cached
  task block: interventions (labels per message, counted in code), human time (also asked of the other models in
  judge.human_time_models) and autonomy (0-5; reported for completed tasks only, in code). Then the
  outputs judge groups each week's tasks into deliverables, and the outcome judge (step "lasting") decides, in two
  stages, whether each task was completed in its own logs, whether its work was finished in a later task, and whether
  its result lasted over the next 14 days (completion moved here from the one-question judges on 2026-11-25; the outcome
  judge replaced the earlier one on 2026-11-24, when the earlier human-time judge and follow-up labeller were removed).
Every judge, what it reads and what it returns: JUDGES.md.

Writes, under work/ (PRIVATE = holds titles, rationales or transcript text; never leaves the machine):

  fulltext.jsonl                each session turn's transcript (prompt, agent text, tool calls and results, capped)  PRIVATE
  continuations.jsonl           sessions that continue a compacted conversation: its summary and parent session    PRIVATE
  judged_tasks.jsonl            task judge on sessions: one line per call                                         PRIVATE
  judged_subagent_tasks.jsonl   task judge on sub-agent runs: one line per call                                   PRIVATE
  tasks.jsonl / tasks.csv       one row per task, sessions then sub-agent runs, with parent links                 PRIVATE
  judged_lasting_stage1.jsonl   lasting-outcome judge, stage 1: one line per person-day batch                      PRIVATE
  judged_lasting_stage2.jsonl   lasting-outcome judge, stage 2: one line per task it re-judged                     PRIVATE
  judged_questions.jsonl        one-question judges: one line per task and question                                PRIVATE
  judged_superseded.jsonl       answers that no longer fit the current tasks (keep_current): read for cost only    PRIVATE
  session_info.jsonl            per session: its project folder (the name of its most common working directory)    PRIVATE
  outputs.jsonl                 outputs judge: per person per week, which tasks serve one deliverable              PRIVATE
  subagent_spans.csv            start and end of every sub-agent transcript (numbers only)

  python3 pipeline.py [STEP ...]     run the given steps in order (default: all); every step is resumable
  STEPS: fulltext tasks subagents questions outputs lasting spans coverage doctor

Settings come from study_config.json (judge model, effort, timeouts; judge.human_time_models: the other models that
also estimate human time, an empty list for the main judge model only). Set CCUSAGE_JUDGE_API_KEY to bill judge calls to an API key we provide
instead of your Claude plan; it is passed to the judge calls only. If that key is an OpenAI key the judges are
requests to OpenAI's API with judge.openai_model (judge_api.py, "The OpenAI path"); if it is an OpenRouter key, to
OpenRouter with judge.openrouter_model, sent on to Anthropic only (judge_api.py, "The OpenRouter path").
"""
import collections
import concurrent.futures as cf
import csv
import datetime as dt
import glob
import json
import math
import os
import re
import subprocess
import sys
import threading
import time

import ccusage as cc
import judge_api

W = os.environ.get("CCUSAGE_WORK") or cc.WORK   # override for tests only
EPISODES = os.path.join(W, "episodes.jsonl")
FULLTEXT = os.path.join(W, "fulltext.jsonl")
AGENTS = os.path.join(W, "agents.jsonl")
JUDGED_TASKS = os.path.join(W, "judged_tasks.jsonl")
JUDGED_SUB = os.path.join(W, "judged_subagent_tasks.jsonl")
TASKS = os.path.join(W, "tasks.jsonl")
LASTING1 = os.path.join(W, "judged_lasting_stage1.jsonl")
LASTING2 = os.path.join(W, "judged_lasting_stage2.jsonl")
OUTPUTS = os.path.join(W, "outputs.jsonl")
SESSION_INFO = os.path.join(W, "session_info.jsonl")
QUESTIONS = os.path.join(W, "judged_questions.jsonl")
SUPERSEDED = os.path.join(W, "judged_superseded.jsonl")   # answers that no longer belong to the current tasks: kept for their cost only
CONTINUATIONS = os.path.join(W, "continuations.jsonl")
RUN_LOG = os.path.join(W, "run_log.jsonl")                                    # per step run: seconds, cost, calls (numbers only)
LEDGER = os.path.join(W, "judge_ledger.jsonl")                                 # every judge request the API answered, used or not: model, token counts, cost (numbers only)
LEDGER_TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_creation_1h_input_tokens", "cache_read_input_tokens", "output_tokens")
FAILURES = os.path.join(W, "judge_failures.jsonl")                            # every failed judge attempt, with its cost (PRIVATE: errors can quote the judge)
COVERAGE = os.path.join(W, "coverage.jsonl")
QUESTION_SCOPE = os.path.join(W, "questions_scope.json")                       # null = every task; else the task ids asked                                  # per task: how well the judges could see it
SPANS = os.path.join(W, "subagent_spans.csv")
JUDGES = os.path.join(cc.HERE, "judges")
TAXONOMY = os.path.join(cc.HERE, "taxonomy_onet_ext.md")

# transcript caps (from the team analysis's full-text judge) and the per-call budget
RESULT_CAP, INPUT_CAP, EPISODE_CAP, BUDGET_CHARS = 1500, 4000, 120_000, 480_000
HUMAN_CAP_MIN, HUMAN_FLOOR_MIN = 15.0, 1.0          # human active time proxy (METHODS.md section 3)
PREV_PROMPT_CAP = 30_000                             # task judge: the previous call's last prompt, as context (a person's message: kept whole in practice)
Q_TASK_CAP, Q_SUB_CAP, Q_CONTEXT_CAP = 200_000, 100_000, 30_000   # Q_SUB_CAP: sub-agent tasks (2026-11-26)          # one-question judges: the whole task block (trimmed, trim_turns); the ask line and what came next (messages)
HORIZON_DAYS = 14                                    # lasting judge: days of later work it reads
L1_BATCH, L1_SAME_DAY, L1_LATER = 20, 40, 60          # stage 1: targets per call; evidence tasks later the same day; on later days
L1_TURN_CAP, L1_TURNS = 600, 6                        # stage 1 targets in brief: each turn's opening and last message; turns shown
L2_TARGET_CAP, L2_SAME, L2_LATER = 40_000, 12, 45     # stage 2: the target's transcript (trimmed); evidence in the same session; later
L2_NEXT_CAP = 20_000                                  # stage 2: the turns that follow the target in its session (trimmed)
L2_AUDIT = 20                                         # stage 2 also re-judges 1 in L2_AUDIT of stage 1's "lasting" verdicts (5%)
CATEGORIES = {"1": "Decide", "2": "Design", "3": "Build", "4": "Run", "5": "Analyze", "6": "Communicate", "0": "None"}
EXTENSION = {"1.4.1", "3.1.8", "3.1.9", "4.1.4", "4.2.5", "4.2.6", "4.4.1", "6.1.5"}   # ours, not Epoch's (taxonomy_onet_ext.md)
ZERO_REASONS = ["none", "not_ai_rd", "too_little_evidence", "ai_rd_no_match"]
TASK_JUDGE_VERSION = 2   # 2026-11-23: tasks (one code each, new_ask); 1 was requests and segments



def jl(path):
    return cc.jl(path) if os.path.exists(path) else []


def judged_by():
    """Which model and effort made a judge record (kept on every record, for cost and comparison across judges)."""
    return dict(model=judge_model(), effort=cc.JUDGE_EFFORT, via="api")   # via: `claude -p` records (before 2026-11-27) have none


def append(path, lock, rec):
    with lock, open(path, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def supersede(step, recs):
    """Move judge answers out of use: they go to work/judged_superseded.jsonl, which is read for the cost of the calls
    (judge_cost, the export's judge_calls) and never for the answers."""
    if recs:
        with open(SUPERSEDED, "a") as fh:
            for r in recs:
                fh.write(json.dumps(dict(r, step=step)) + "\n")


def keep_current(path, step, is_current, key="key"):
    """Keep in a judge file only the answers that belong to the current tasks: per key the latest one, and only if
    is_current(record). The rest are superseded. Task ids are handed out by position, so after the logs are read again
    (a second extract into the same results folder) an id can name a different task; an answer saved under that id
    before must not be read as the new task's. Every step calls this with its current input signatures before it
    decides what to ask. Returns how many answers were moved."""
    old = jl(path)
    last = {r[key]: n for n, r in enumerate(old)}
    keep = [r for n, r in enumerate(old) if last[r[key]] == n and is_current(r)]
    if len(keep) < len(old):
        ids = {id(r) for r in keep}
        supersede(step, [r for r in old if id(r) not in ids])
        with open(path, "w") as fh:
            for r in keep:
                fh.write(json.dumps(r) + "\n")
    return len(old) - len(keep)


# Secrets are replaced before any text goes to a judge (patterns from analysis/maintainer/make_judged_export.py).
# Best effort: known key and token formats, credentials inside URLs and command lines, and values written next to a
# secret-looking name. A secret in another form (a bare password in a sentence, a bare hex key with no name) is not caught.
# Text from a tool call is JSON, where a new line is the two characters \n: so "start of a word" also holds after \n, \t
# and \r (a key alone on a line of a file write or heredoc, 2026-12-15), and a value ends at such an escape.
_START = r"(?:(?<![A-Za-z0-9_])|(?<=\\[ntr]))"
_PEM = r"-----BEGIN [A-Z ]*PRIVATE KEY[A-Z ]*-----"
_PEM_END = r"-----END [A-Z ]*PRIVATE KEY[A-Z ]*-----"
SECRET_PATTERNS = re.compile(_START + "(?:" + "|".join([   # one start for all the prefixes: a prefix inside a word is not a key
    r"sk-ant-[A-Za-z0-9_\-]{20,}", r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}", r"hf_[A-Za-z0-9]{20,}",
    r"gh[pousr]_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}", r"(?:AKIA|ASIA)[0-9A-Z]{16}", r"AIza[0-9A-Za-z_\-]{30,}",
    r"xox[abceprs]-[A-Za-z0-9\-]{10,}", r"xapp-[A-Za-z0-9\-]{10,}",          # Slack: bot, user, app-level, refresh, client
    r"(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}",                        # Stripe
    r"lin_(?:api|oauth)_[A-Za-z0-9]{20,}", r"ops_[A-Za-z0-9+/=_\-]{40,}",    # Linear, 1Password
    r"tskey-[A-Za-z0-9\-]{16,}", r"glpat-[A-Za-z0-9_\-]{20,}", r"npm_[A-Za-z0-9]{30,}",   # Tailscale, GitLab, npm
    r"SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}",                         # SendGrid
    r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*"         # JWT
]) + ")|" + "|".join([
    # a private key block (PEM or PGP). Its END line may be missing, cut off by a length cap: then the key lines after
    # BEGIN go. (Its BEGIN line may be missing for the same reason: _key_tail, below.)
    _PEM + r"(?:[\s\S]*?" + _PEM_END + r"|(?:[A-Za-z0-9+/=\s]|\\[ntr]|^[A-Za-z\-]+: .*$)*)",
    r"https://hooks\.slack\.com/[A-Za-z0-9/_\-]+",                         # Slack webhook
    r"(?<=://)[^\s/:@\"']+:[^\s/@\"']+(?=@)",                              # scheme://user:password@host
    r"(?i:(?<=bearer ))[A-Za-z0-9._~+/=\-]{20,}"]), re.M)                  # Authorization: Bearer ...

# Secrets on a command line or in an HTTP header: group 1 is kept, the rest of the match is replaced.
_NOT_COUNT = "".join(rf"(?<!{w}[_\-])" for w in ("max", "min", "num", "new", "eos", "bos", "pad", "sep", "stop", "special"))
SECRET_COMMANDS = re.compile("|".join([
    # --password VALUE, --db-password VALUE, --hf-token VALUE (with = it is a name=value, below). Not --max-tokens 100.
    r"(?i:(--(?:[a-z0-9]+[_\-])*(?:passw(?:or)?d|passphrase|pwd|secret|api[_\-]?key|access[_\-]?key|secret[_\-]?key|" + _NOT_COUNT
    + r"token)(?:\s|\\[ntr])+\\?[\"']?))(?![\-$<{\[|/.])(?:(?!\\[ntr\"'])[^\s\"'`;|&<>]){4,}",
    r"(\b(?:mysql|mysqldump|mysqladmin|mysqlimport|mariadb|mariadb-dump)\b[^\n|;&]{0,300}?\s-p)(?![\s$])(?:(?!\\[ntr\"'])[^\s\"'`;|&]){1,}",   # mysql -pVALUE
    r"(\bsshpass\s+-p\s*[\"']?)(?![$])(?:(?!\\[ntr\"'])[^\s\"'`;|&]){1,}",
    r"(\b(?:curl|wget|http|https)\b[^\n|;&]{0,300}?\s(?:-u|--user|--proxy-user)(?:\s+|=)\\?[\"']?(?![$])[^\s:\"'\\]+:)(?![$])(?:(?!\\[ntr\"'])[^\s\"'`;|&]){1,}",   # curl -u user:password
    # Authorization: Basic ..., Proxy-Authorization: Digest ..., Authorization: <anything>
    r"(?i:(\bauthorization\\?[\"']?\s*[:=]\s*\\?[\"']?(?:(?:basic|bearer|token|digest|negotiate|apikey)\s+)?))(?![$<{\[\s])(?:(?!\\[ntr\"'])[^\s\"'`,;]){8,}",
    # Cookie: name=value; name=value  and  Set-Cookie: ...  (to the end of the line or the string)
    r"(?i:(\b(?:set-)?cookie\\?[\"']?\s*:\s*\\?[\"']?))(?![$<{\[])[A-Za-z0-9_.\-]+=(?:(?!\\[ntr\"'])[^\n\"'])+",
]))

# name = value, name: value, "name": "value" where the name says it is a secret: the name is kept, the value replaced.
# A bare lower-case `token` is not such a name (max_tokens=, eos_token= fill ML logs); access_token and MY_TOKEN are.
# Left alone, because real logs are full of them: a value that is a $VARIABLE, a path, a placeholder in <> or {}, the
# name of an environment variable (api_key_env: OPENAI_API_KEY), a word such as None or true, a call or a lookup
# (getpass(), os.environ[...]) or a quoted string with a space in it (a shell command, a sentence).
# A value in capitals or digits only is a secret unless it reads as a variable's name (2026-12-15: DB_PASSWORD=HUNTER2HUNTER2,
# an upper-case hex key). A password may be short: 4 characters are enough next to a password name, 8 next to the others.
# Inside a tool call the quotes are escaped (\"password\": \"...\"): read alike.
SECRET_ASSIGN = re.compile(
    r"""((?i:(?:passw(?:or)?d|passphrase|pwd|secret|api[_\-]?key|access[_\-]?key|private[_\-]?key|account[_\-]?key|shared[_\-]?access[_\-]?key|(?:auth|access|api|bearer|refresh|session|bot)[_\-]?token)[\w\-]{0,40})"""
    r"""|TOKEN)((?:\\?["'])?\s*[=:]\s*)(?:(\\?")((?:(?!\\?")[^\s])+)\\?"|(\\?')((?:(?!\\?')[^\s])+)\\?'|((?:(?!\\[ntr"'])[^\s"'`,;()\[\]{}<>])+))""")
_ENV_NAME = re.compile(r"[A-Z]+|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")          # OPENAI_API_KEY, REQUIRED: a name, not a secret
_NOT_A_VALUE = re.compile(r"(?i)(?:none|null|nil|true|false|undefined|required|optional|string|str|hidden|changeme|redacted|\*+|x+|\.+)$")
_SHORT_OK = re.compile(r"(?i)^(?:passw(?:or)?d|passphrase|pwd)")


def _assign(m):
    name, sep = m.group(1), m.group(2)
    quote = m.group(3) or m.group(5) or ""
    value = m.group(4) or m.group(6) or m.group(7) or ""
    bare = m.group(7) is not None
    end = m.string[m.end():m.end() + 1]
    if (value[:1] in "$<{[|" or (bare and (value[:1] in "/.\\-" or end in ("(", "[")))
            or len(value) < (4 if _SHORT_OK.match(name) else 8)
            or _ENV_NAME.fullmatch(value.rstrip("=")) or _NOT_A_VALUE.match(value)):
        return m.group()
    return f"{name}{sep}{quote}[REDACTED_KEY]{quote}"


# The catch-all, after the rules above (2026-12-15): a long run of key characters that reads as random is replaced, whatever
# made it. Strict on purpose: 20 characters or more, letters and digits both, and its letters do not read as words.
# Left alone: hex (git hashes, checksums, UUIDs: they fill logs and say nothing), numbers and dates, names in
# snake_case, kebab-case or CamelCase, paths, and package integrity hashes (sha512-...).
# A run with / or + in it may be a path: it must be 40 characters or more, in mixed case with digits, and as mixed as
# random text (an AWS secret access key is 40 characters of base64 with no prefix).
RANDOM_RUN = re.compile(r"(?<![A-Za-z0-9+/=_\-])[A-Za-z0-9+/=_\-]{20,}(?![A-Za-z0-9+/=_\-])")
_HEX_LIKE = re.compile(r"[0-9a-fA-F_\-]+=*$")
_INTEGRITY = re.compile(r"sha(?:1|256|384|512)-")
# the pairs of letters English words are made of: a run whose letters seldom form them is not words
_COMMON_PAIRS = frozenset("""th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng se ha as ou io le ve co me de hi
ri ro ic ne ea ra ce li ch ll be ma si om ur ca el ta la ns di fo ho pe ec pr no ct us ac ot il tr ly nc et ut ss so rs un lo wa ge ie
wh ee wi em ad ol rt po we na ul ni ts mo ow pa im mi ai sh""".split())   # the 110 most common: 16% of all pairs, most of English


def _reads_as_words(v):
    """Whether the letters of v mostly form the pairs English words are made of (a name, a slug), not random text:
    words score about 0.6, random letters about 0.16."""
    parts = re.split(r"[_\-]", v)
    if len(parts) > 1 and all(x.isalpha() or x.isdigit() or len(x) <= 2 for x in parts):   # claude-fable-5-2-20261201: a slug
        return True
    pairs = [a + b for a, b in zip(v.lower(), v.lower()[1:]) if a.isalpha() and b.isalpha()]
    return len(pairs) < 4 or sum(p in _COMMON_PAIRS for p in pairs) / len(pairs) >= 0.35


def _entropy(v):
    return -sum(n / len(v) * math.log2(n / len(v)) for n in collections.Counter(v).values())


def _random_mass(core):
    """How many characters of core sit in parts (between _ and -) that are neither a word, a number, hex (a UUID, a
    hash) nor short: mcp__87d7979b-bfc6-4f79__slack_read_thread has none, a key has nearly all of its length."""
    return sum(len(x) for x in re.split(r"[_\-]", core)
               if len(x) >= 8 and not x.isdigit() and not re.fullmatch(r"[0-9a-fA-F]+", x) and not _reads_as_words(x))


def _is_random(core, slashed=False):
    if (len(core) < 20 or not re.search(r"[0-9]", core) or not re.search(r"[A-Za-z]", core) or _HEX_LIKE.match(core)
            or _INTEGRITY.match(core) or _reads_as_words(core)):
        return False
    if slashed:
        return bool(len(core) >= 40 and re.search(r"[a-z]", core) and re.search(r"[A-Z]", core) and _entropy(core) >= 4.4)
    return _random_mass(core) >= 16 and _entropy(core) >= 3.5


def _random_run(m):
    v, lead = m.group(), ""
    if m.start() and m.string[m.start() - 1] == "\\" and v[0] in "ntr":   # the n of a JSON \n is not part of the run
        v, lead = v[1:], m.group()[0]
    core = v.rstrip("=")
    if _INTEGRITY.match(v):
        return m.group()
    if ("/" in core or "+" in core) and _is_random(core, slashed=True):   # base64 with / or + in it, as a whole
        return lead + "[REDACTED_KEY]"
    # otherwise piece by piece: a key after NAME= or as one part of a path or a URL
    parts = re.split(r"([/=+])", v)
    if len(parts) == 1:
        return lead + "[REDACTED_KEY]" if _is_random(core) else m.group()
    out = "".join("[REDACTED_KEY]" if _is_random(x) else x for x in parts)
    return lead + out if out != v else m.group()


# A secret a person states in words: "the password is hunter2", "token was abc12345". The value must hold a letter and
# a digit ("the password is incorrect" is left alone), 6 characters for a password and 8 for the others.
SECRET_SAID = re.compile(r"""(?i:\b(passw(?:or)?d|passphrase|pwd|secret|(?:api[ _\-]?)?key|token|credential)s?\s+(?:is|was|are|=|:|->)\s*[`"']?)"""
                         r"""((?=[^\s`"']*[0-9])(?=[^\s`"']*[A-Za-z])(?![$<{\[/])[^\s`"',;()<>]{6,})""")


def _said(m):
    word, value = m.group(1).lower(), m.group(2).rstrip(".")
    short = word.lstrip().startswith(("pass", "pwd"))
    if len(value) < (6 if short else 8) or _ENV_NAME.fullmatch(value) or value.startswith("[REDACTED"):
        return m.group()
    return m.group(1) + "[REDACTED_KEY]" + m.group(2)[len(value):]


_KEY_END = re.compile(_PEM_END)
_KEY_LINES = re.compile(r"(?:[A-Za-z0-9+/=]|\s|\\[ntr])*\Z")


def _key_tail(text):
    """A private key whose BEGIN line is missing (cut off by a length cap): the key lines before its END line go. Done
    backwards from each END line, which is rare: a pattern for it would be tried at every word of the text."""
    out, at = [], 0
    for m in _KEY_END.finditer(text):
        start = _KEY_LINES.search(text, max(at, m.start() - 20_000), m.start()).start()
        out += [text[at:start], "[REDACTED_KEY]"] if m.start() - start >= 16 else [text[at:m.end()]]
        at = m.end()
    return "".join(out) + text[at:] if out else text


def scrub(text):
    """Replace common API key and token formats, credentials in URLs, command lines and HTTP headers, and values
    written next to a secret-looking name (password, secret, api_key, ...) with [REDACTED_KEY]. Best effort, not a
    guarantee. Run it on text before the text is cut to length: a key cut in two is not recognised."""
    text = SECRET_PATTERNS.sub("[REDACTED_KEY]", text)
    if "PRIVATE KEY" in text:
        text = _key_tail(text)
    text = SECRET_COMMANDS.sub(lambda m: next(g for g in m.groups() if g is not None) + "[REDACTED_KEY]", text)
    text = SECRET_ASSIGN.sub(_assign, text)
    text = SECRET_SAID.sub(_said, text)
    return RANDOM_RUN.sub(_random_run, text)


# ---------------------------------------------------------------- secrets by where they come from (2026-12-15)
# Whatever a credentials file holds, and whatever a command that prints credentials prints, is left out whole: no rule
# has to recognise the secret. The judges still see that the step happened (the file's path, the command).
NOT_SHOWN_FILE = "[contents of a credentials file; not shown]"
NOT_SHOWN_OUTPUT = "[output of a command that reads credentials; not shown]"
NOT_SHOWN_COMMAND = "[a command that writes a credentials file; not shown]"
_SECRET_FILE = (r"""(?:[^\s"'`;|&<>()=]*[/\\])?(?:"""
                r"""\.env(?:\.(?!example|sample|template|dist|defaults?\b)[\w\-]+)*|[\w\-]+\.env|\.envrc"""
                r"""|[\w.\-]+\.(?:pem|key|p12|pfx|jks|keystore|ppk|kdbx|tfstate|tfvars)(?:\.backup)?"""
                r"""|id_(?:rsa|dsa|ecdsa|ed25519)|\.netrc|_netrc|\.pgpass|\.npmrc|\.pypirc|\.htpasswd|\.git-credentials|\.vault-token|\.boto|\.s3cfg"""
                r"""|\.?credentials(?:\.[\w\-]+)?|client_secret[\w.\-]*\.json|service[_\-]?account[\w.\-]*\.json|secrets?\.(?:json|ya?ml|toml|env|txt|ini)"""
                r"""|kubeconfig|(?<=\.kube[/\\])config|(?<=\.docker[/\\])config\.json|(?<=gh[/\\])hosts\.yml|(?<=huggingface[/\\])token|(?<=\.codex[/\\])auth\.json"""
                r"""|environ(?<=/proc/self/environ)"""
                r""")(?![\w.\-/\\])""")
SECRET_FILE = re.compile(r"""(?:^|(?<=[\s"'`;|&<>()=]))""" + _SECRET_FILE)
_READERS = (r"cat|bat|less|more|head|tail|nl|tac|grep|egrep|fgrep|rg|ag|awk|gawk|sed|cut|sort|uniq|strings|xxd|od|hexdump|base64|jq|yq|diff|cmp|"
            r"type|gc|Get-Content|openssl|ssh-keygen|gpg|age|sops|envsubst")   # programs that print what they read
SECRET_PRINTED = re.compile(r"""(?:^|[;|&]|\n|\$\()\s*(?:sudo\s+)?(?:"""
    r"""printenv\b|env\s*(?:$|[;|&>\n])|export\s+-p\b|set\s*(?:$|[;|&\n])|declare\s+-x\s*(?:$|[;|&\n])"""
    r"""|gh\s+auth\s+(?:token|status\b[^\n;|&]*(?:-t\b|--show-token))|git\s+credential\s+fill"""
    r"""|aws\s+(?:configure\s+(?:get|list|export-credentials)|sts\s+(?:get-session-token|assume-role\S*|get-federation-token)|secretsmanager\s+get-secret-value|ssm\s+get-parameters?\b|ecr\s+get-login-password)"""
    r"""|gcloud\s+(?:auth\s+(?:application-default\s+)?print-(?:access|identity)-token|secrets\s+versions\s+access)"""
    r"""|az\s+(?:account\s+get-access-token|keyvault\s+secret\s+show)"""
    r"""|op\s+(?:read|item\s+get|inject|run)\b|bw\s+get\b|lpass\s+show\b|pass\s+show\b|secret-tool\s+lookup\b|keyring\s+get\b|doppler\s+secrets\b"""
    r"""|security\s+find-(?:generic|internet)-password|vault\s+(?:kv\s+get|read|token\s+lookup|print\s+token)"""
    r"""|kubectl\s+(?:get\s+secrets?\b|create\s+token\b|config\s+view\b[^\n;|&]*--raw)|heroku\s+config\b|docker\s+(?:compose\s+)?config\b|fly\s+secrets\b|vercel\s+env\s+pull"""
    r"""|(?:echo|printf)\b[^\n;|&>]*\$\{?\w*(?:TOKEN|SECRET|PASSW|_PWD|PWD_|KEY|CREDENTIAL|AUTH)\w*\}?[^\n;|&>]*(?:$|[;\n]|&&)"""
    r""")""", re.M)
_READS_SECRET_FILE = re.compile(r"""(?:^|[;|&(]|\\n|\n|\$\()\s*(?:sudo\s+)?(?:""" + _READERS + r""")\b[^\n;|&]{0,400}?(?<=[\s"'`=<])""" + _SECRET_FILE)
_WRITES_SECRET_FILE = re.compile(r"""(?:>>?\s*|\btee\s+(?:-a\s+)?)["']?""" + _SECRET_FILE)
_PATH_KEYS = ("file_path", "path", "notebook_path", "filename", "file", "target_file")


def secret_source(name, inp):
    """What a tool call has to do with credentials, from its input alone: "file" (it reads or writes a credentials
    file: its contents go, in the call and in its result), "output" (a command that prints credentials: its result
    goes), "command" (a command that writes a credentials file: the command and its result go), or None."""
    if not isinstance(inp, dict):
        return None
    if any(isinstance(inp.get(k), str) and SECRET_FILE.fullmatch(inp[k].strip()) for k in _PATH_KEYS):
        return "file"
    cmd = inp.get("command") if "command" in inp else inp.get("cmd")
    cmd = " ".join(map(str, cmd)) if isinstance(cmd, list) else cmd
    if isinstance(cmd, str) and cmd:
        if _WRITES_SECRET_FILE.search(cmd):
            return "command"
        if SECRET_PRINTED.search(cmd) or _READS_SECRET_FILE.search(cmd):
            return "output"
    return None


def without_secret_source(inp, kind):
    """The tool input as the judges see it when the call touches credentials: paths and settings stay, text goes."""
    if kind == "file":
        return {k: (v if k in _PATH_KEYS or not isinstance(v, (str, list, dict)) or (isinstance(v, str) and len(v) < 40 and k not in ("content", "new_string", "old_string"))
                    else NOT_SHOWN_FILE) for k, v in inp.items()}
    if kind == "command":
        return {k: (NOT_SHOWN_COMMAND if k in ("command", "cmd") else v) for k, v in inp.items()}
    return inp


# ---------------------------------------------------------------- how many judge calls run at once
# A judge call is one request to Claude's or OpenAI's API (judge_api.py). Until 2026-11-27 it was a `claude -p` program of 170
# to 190 MB, the pools nest (4 tasks, and per task the remaining questions and models at once), and 24 and more of them
# ran together: an 8 GB machine was killed by the operating system. A request costs almost no memory, so what limits the
# calls now is the account's rate limit: one cap over every pool, halved when the API says it is rate-limited.
MAX_CALLS = 24          # the most judge calls in flight at once
HALVE_EVERY = 30        # seconds: many calls are told "rate-limited" at the same moment; the cap halves once for them


def max_calls():
    """The cap on judge calls in flight; CCUSAGE_MAX_JUDGE_CALLS overrides it (CCUSAGE_MAX_JUDGE_PROCESSES: its old name)."""
    try:
        return max(1, int(os.environ.get("CCUSAGE_MAX_JUDGE_CALLS") or os.environ.get("CCUSAGE_MAX_JUDGE_PROCESSES") or MAX_CALLS))
    except ValueError:
        return MAX_CALLS


# Free memory: `estimate` prints it and warns when little is free (the kit's own process still needs some).
def _read(path):
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None


def _stat(text, name):
    m = re.search(rf"^{name}\s+(\d+)", text or "", re.M)
    return int(m.group(1)) if m else 0


def cgroup_memory(root="/sys/fs/cgroup"):
    """(free, total) bytes of this container's memory limit, or None without a limit. File cache that can be dropped
    counts as free. cgroup v2 first, then v1."""
    mx, cur = _read(f"{root}/memory.max"), _read(f"{root}/memory.current")
    if mx and cur and mx.strip().isdigit():
        return int(mx) - int(cur) + _stat(_read(f"{root}/memory.stat"), "inactive_file"), int(mx)
    mx, cur = _read(f"{root}/memory/memory.limit_in_bytes"), _read(f"{root}/memory/memory.usage_in_bytes")
    if mx and cur and mx.strip().isdigit() and int(mx) < 2 ** 60:   # v1 writes a huge number for "no limit"
        return int(mx) - int(cur) + _stat(_read(f"{root}/memory/memory.stat"), "total_inactive_file"), int(mx)
    return None


def meminfo_memory(text):
    """(free, total) bytes from /proc/meminfo, or None."""
    a, t = re.search(r"^MemAvailable:\s+(\d+) kB", text or "", re.M), re.search(r"^MemTotal:\s+(\d+) kB", text or "", re.M)
    return (int(a.group(1)) * 1024, int(t.group(1)) * 1024) if a and t else None


def vm_stat_memory(text, total):
    """(free, total) bytes from macOS `vm_stat`: pages that are free or can be given up at once. macOS compresses and
    swaps before it kills, so this is a rough reading."""
    size = re.search(r"page size of (\d+) bytes", text or "")
    pages = [re.search(rf"^Pages {k}:\s+(\d+)", text or "", re.M) for k in ("free", "inactive", "speculative", "purgeable")]
    if not size or not pages[0] or not total:
        return None
    return sum(int(m.group(1)) for m in pages if m) * int(size.group(1)), total


def free_memory():
    """(free, total) bytes, the tightest of what this machine reports, or None when nothing can be read.
    CCUSAGE_FREE_MEMORY_MB sets it by hand (tests, and a trial run of a small machine)."""
    forced = os.environ.get("CCUSAGE_FREE_MEMORY_MB")
    if forced:
        return int(float(forced) * 2 ** 20), 8 * 2 ** 30
    found = [x for x in (cgroup_memory(), meminfo_memory(_read("/proc/meminfo"))) if x]
    if not found and sys.platform == "darwin":
        try:
            total = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout)
            found = [vm_stat_memory(subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout, total)]
        except (OSError, ValueError, subprocess.SubprocessError):
            found = []
    found = [x for x in found if x]
    return min(found) if found else None


class JudgeGate:
    """Counts the judge calls of every pool: a call waits while `cap` others are in flight."""

    def __init__(self, cap=None):
        self.cap = cap or max_calls()
        self.cond, self.running, self.peak, self.halved_at = threading.Condition(), 0, 0, None

    def __enter__(self):
        with self.cond:
            while self.running >= self.cap:
                self.cond.wait(1.0)
            self.running += 1
            self.peak = max(self.peak, self.running)
        return self

    def __exit__(self, *exc):
        with self.cond:
            self.running -= 1
            self.cond.notify_all()

    def rate_limited(self):
        """The API said the account is rate-limited: from now on at most half as many calls as are in flight.
        Returns the new cap, or None when it was halved moments ago for the same burst."""
        with self.cond:
            now = time.monotonic()
            if self.halved_at is not None and now - self.halved_at < HALVE_EVERY:
                return None
            self.halved_at, self.cap = now, max(1, min(self.cap, self.running) // 2)
            return self.cap

    def describe(self):
        return f"up to {self.cap} judge call(s) at once"


GATE = JudgeGate()


def judge_key():
    """The API key the judges are billed to: CCUSAGE_JUDGE_API_KEY, or ANTHROPIC_API_KEY outside the skill. With
    CCUSAGE_REQUIRE_JUDGE_KEY set (the skill sets it) only the first counts: the participant's own key is never used.
    No key, no call: the judges do not run on a Claude login (they did, through `claude -p`, until 2026-11-27).
    An OpenAI key counts only as CCUSAGE_JUDGE_API_KEY: OPENAI_API_KEY is never read, so having one set in a shell
    does not send log text to OpenAI."""
    key = os.environ.get("CCUSAGE_JUDGE_API_KEY")
    if not key and not os.environ.get("CCUSAGE_REQUIRE_JUDGE_KEY"):
        key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise KeyRefused("no judge API key: set CCUSAGE_JUDGE_API_KEY (the judges are billed to it; they do not run on a Claude login)")
    return key


def judge_provider():
    """'anthropic', 'openai' or 'openrouter': whose API the judges call, from the judge key (judge_api.provider_of). Without a key
    (steps that make no call, and tests with a stand-in judge) it is Anthropic's unless CCUSAGE_JUDGE_PROVIDER says otherwise."""
    try:
        return judge_api.provider_of(judge_key())
    except KeyRefused:
        return judge_api.provider_of("")
    except judge_api.BadKey as e:   # the key and CCUSAGE_JUDGE_PROVIDER name different companies: the run stops
        raise KeyRefused(str(e)) from None


def judge_model():
    """The main judge model: judge.model in study_config.json, judge.openai_model for an OpenAI key, or
    judge.openrouter_model (the same Claude model under OpenRouter's name) for an OpenRouter key."""
    provider = judge_provider()
    if provider == "openai":
        return cc.CFG["judge"]["openai_model"]
    if provider == "openrouter":
        return cc.CFG["judge"].get("openrouter_model") or judge_api.openrouter_id(cc.JUDGE_MODEL)
    return cc.JUDGE_MODEL


JUDGE_FILES = (JUDGED_TASKS, JUDGED_SUB, QUESTIONS, OUTPUTS, LASTING1, LASTING2)   # the answers in use (not superseded ones or failures)


def judged_models():
    """How many of the judge answers in use each model gave."""
    return collections.Counter(r["model"] for f in JUDGE_FILES for r in jl(f) if r.get("model"))


def judged_model():
    """The model that gave most of the judge answers in use: what a report says judged it (the report step has no key
    to tell it). The configured model when nothing is judged yet."""
    top = judged_models().most_common(1)
    return top[0][0] if top else judge_model()


def check_one_provider():
    """Stop when the results folder holds answers from the other company's models than the key now set: a person's
    tasks must not be judged half by Claude and half by an OpenAI model. Does nothing without a key."""
    try:
        judge_key()
    except KeyRefused:
        return
    mine = judge_provider()
    other = sorted(m for m in judged_models() if judge_api.provider_of_model(m) not in (None, mine))
    if other:
        raise SystemExit(f"this results folder was judged with {', '.join(other)}, and the key now set is {judge_api.NAMES[mine]} key. "
                         "Answers from two companies' models are not mixed. Use the same kind of key as before, or run "
                         "`estimate` again to start a new results folder.")
    # nor two judge models of one company (2026-12-03: answers from an older copy's Sonnet, continued with Opus)
    norm = lambda m: str(m).split("/")[-1].replace(".", "-")   # noqa: E731  Anthropic's and OpenRouter's names
    main = collections.Counter(r["model"] for f in JUDGE_FILES for r in jl(f) if r.get("model") and r.get("question") != OTHER_MODEL)
    other = sorted(m for m in main if norm(m) != norm(judge_model()))
    if other:
        raise SystemExit(f"this results folder was judged with {', '.join(other)}, and the judge model is now {judge_model()}. "
                         "Answers from two judge models are not mixed: run `estimate` again to start a new results folder.")


def _busy(status):
    if status == 429:
        cap = GATE.rate_limited()
        if cap:
            print(f"the API says the account is rate-limited: at most {cap} judge call(s) at once from now on", flush=True)


def judge_call(system, schema, prompt, timeout=None, model=None, usage=False):
    """One judge call: one request to Claude's or OpenAI's API (judge_api.py; the key decides which), no tools.
    Returns the answer and what the call cost at the list prices in study_config.json; with usage=True also the API's
    token counts under Claude's names (to check prompt-cache reads)."""
    system, prompt = scrub(system), scrub(prompt)   # key-like text is replaced before anything goes to a judge
    system, prompt = system.replace("\x00", ""), prompt.replace("\x00", "")   # a NUL in log text (2026-11-27)
    key, model = judge_key(), model or judge_model()
    try:
        with GATE:   # waits while the cap on calls in flight is reached
            out, u = judge_api.call(system, schema, prompt, model, cc.JUDGE_EFFORT, timeout or cc.CFG["judge"]["timeout_seconds"],
                                    key, on_busy=_busy)
    except judge_api.Limit as e:
        raise UsageLimit(f"the API reported a limit: {e}") from None
    except judge_api.BadKey as e:
        raise KeyRefused(str(e)) from None
    except judge_api.ApiError as e:
        _TL.cost = call_cost(model, e.usage) if e.usage else 0.0   # an answer that could not be used was still paid for
        _ledger(model, e.usage, _TL.cost, False)
        raise (JudgeRefused if isinstance(e, judge_api.Refusal) else RuntimeError)(f"judge error: {e}") from None
    cost = call_cost(model, u)
    _TL.cost = cost   # spent even if the answer is then rejected
    _ledger(model, u, cost, True)
    return (out, cost, u) if usage else (out, cost)


_LEDGER_LOCK = threading.Lock()


def call_cost(model, u):
    """What a call cost: OpenRouter's own figure (usage.cost, what it charged, OpenRouter's fee included) when the
    reply has one, else the token counts at the list prices in study_config.json."""
    c = (u or {}).get("cost")
    if isinstance(c, (int, float)) and not isinstance(c, bool):
        return float(c)
    return cc.price(model, u or {}) or 0.0


def _ledger(model, u, cost, ok):
    """One line in work/judge_ledger.jsonl for a judge request the API answered, and so billed, whether or not its
    answer was used: the model asked for, the model the reply says answered (served_model), the token counts the API reported (under Claude's names for both companies) and their
    cost at the list prices in study_config.json. Numbers only. This is what the analysis itself cost (analysis_cost):
    a judge record can be dropped or replaced later, the request was still paid for."""
    if not u:
        return
    tokens = {k: int(u.get(k) or 0) for k in LEDGER_TOKENS}
    tokens["cache_creation_1h_input_tokens"] = int((u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0)
    rec = dict(at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), model=model, ok=bool(ok), cost=round(cost or 0.0, 6), **tokens)
    if u.get("reasoning_tokens"):
        rec["reasoning_tokens"] = int(u["reasoning_tokens"])   # OpenAI: part of output_tokens, not added to it
    for k in ("served_model", "served_by"):   # what the reply says answered: the API's own model id, and OpenRouter's provider
        if u.get(k):
            rec[k] = str(u[k])[:100]
    try:
        with _LEDGER_LOCK, open(LEDGER, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass   # the cost is still on the judge record


class UsageLimit(RuntimeError):
    """The account hit a usage, weekly or spend limit: the run stops and nothing is recorded as failed (2026-11-26)."""


class KeyRefused(UsageLimit):
    """There is no key, or the API did not accept it: the run stops the same way, with its own message."""


STOP = threading.Event()   # set when a limit is hit: the remaining calls of the step are skipped


class JudgeRefused(RuntimeError):
    """The judge model declined to answer this call on content grounds (judge_api.Refusal)."""


REFUSAL_ATTEMPTS = 2   # a declined input is declined again: after the second refusal the item is not asked a third time
DECLINED = "the model declined to answer"   # judge_api's wording, for failures logged before refusals were marked


class GaveUp(RuntimeError):
    """A judge call failed max_attempts_total times over all runs, or the judge model declined it REFUSAL_ATTEMPTS
    times: it is recorded as failed and not tried again. why: "refusal" or "error", kept on the record as not_judged."""
    why = "error"


_TL = threading.local()   # the cost of the latest judge call in this thread, kept when a check on its answer fails
_FAIL_LOCK = threading.Lock()
_FAILS = {}


def max_attempts_total():
    j = cc.CFG["judge"]
    return j.get("max_attempts_total") or 2 * j["attempts_per_call"]


def _fail_counts():
    """Failed attempts per call key, and under ("refusal", key) those where the judge model declined. Held with _FAIL_LOCK."""
    if FAILURES not in _FAILS:
        c = _FAILS[FAILURES] = collections.Counter()
        for x in jl(FAILURES):
            c[x["key"]] += 1
            if x.get("refusal") or DECLINED in str(x.get("error")):
                c["refusal", x["key"]] += 1
    return _FAILS[FAILURES]


def failed_attempts(key):
    """How many attempts at this call have failed so far, over all runs (work/judge_failures.jsonl)."""
    with _FAIL_LOCK:
        return _fail_counts()[key]


def refusals(key):
    """How many of them the judge model declined."""
    with _FAIL_LOCK:
        return _fail_counts()["refusal", key]


def why_failed(key):
    """Why a call was given up: "refusal" (the judge model declined it REFUSAL_ATTEMPTS times) or "error"."""
    return "refusal" if refusals(key) >= REFUSAL_ATTEMPTS else "error"


def record_failure(key, what, err, cost):
    refused = isinstance(err, JudgeRefused)
    with _FAIL_LOCK:
        c = _fail_counts()
        c[key] += 1
        c["refusal", key] += refused
        with open(FAILURES, "a") as fh:
            fh.write(json.dumps(dict(key=key, what=what, error=str(err)[:500], cost=cost, model=judge_model(), **({"refusal": True} if refused else {}),
                                     at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))) + "\n")


def with_retries(fn, what, key=None):
    """Call fn (a judge call and the checks on its answer) up to attempts_per_call times in this run. Every failed
    attempt is logged with its cost in work/judge_failures.jsonl. key names the call (with its input signature, so a
    changed input starts afresh); once it has failed max_attempts_total times over all runs (default: twice
    attempts_per_call), GaveUp is raised and the caller records the item as failed instead of trying again. A call the
    judge model declined on content grounds is given up sooner, in the same run: after REFUSAL_ATTEMPTS refusals."""
    key = key or what

    def gave_up(err=None):
        why = why_failed(key)
        ex = GaveUp(f"{what}: " + (f"the judge model declined it {refusals(key)} times, not judged" if why == "refusal" else
                                   f"gave up after {failed_attempts(key)} failed attempts") + (f": {err}" if err else ""))
        ex.why = why
        return ex
    left = max_attempts_total() - failed_attempts(key)
    if left <= 0 or refusals(key) >= REFUSAL_ATTEMPTS:
        raise gave_up()
    err = None
    for _ in range(min(cc.CFG["judge"]["attempts_per_call"], left)):
        _TL.cost = 0.0
        try:
            return fn()
        except UsageLimit:
            raise                     # not the item's fault: never counted against it
        except Exception as ex:   # noqa: BLE001  any failure, up to N attempts
            err = ex
            record_failure(key, what, ex, getattr(_TL, "cost", 0.0))
            if refusals(key) >= REFUSAL_ATTEMPTS:
                break
    if failed_attempts(key) >= max_attempts_total() or refusals(key) >= REFUSAL_ATTEMPTS:
        raise gave_up(err)
    raise RuntimeError(f"{what}: {err}")


def run_parallel(fn, items, n, label):
    """Run fn over items with n workers; failures are reported and skipped (a re-run picks them up)."""
    spent, failed, no_key = 0.0, 0, []
    if items:
        print(f"{label}: {GATE.describe()}", flush=True)

    def guarded(x):
        if STOP.is_set():
            return 0.0
        try:
            return fn(x)
        except UsageLimit as e:
            if not STOP.is_set():
                print(f"{label}: {e}", flush=True)
            if isinstance(e, KeyRefused):
                no_key.append(str(e))
            STOP.set()
            return 0.0
    with cf.ThreadPoolExecutor(n) as ex:
        for f in cf.as_completed([ex.submit(guarded, x) for x in items]):
            try:
                spent += f.result()
            except Exception as e:   # noqa: BLE001
                failed += 1
                print(f"{label}: a call failed and will be retried on the next run ({str(e)[:160]})", flush=True)
    if no_key:
        raise SystemExit(f"{label}: stopped: {no_key[0]}. Nothing was recorded as failed; run the same command again with a working key.")
    if STOP.is_set():
        raise SystemExit(f"{label}: stopped because the account hit a usage, weekly or spend limit (usage this run ≈ ${spent:.2f}). "
                         "Nothing was recorded as failed; run the same command again after the limit resets and it continues.")
    print(f"{label}: done; usage this run ≈ ${spent:.2f}" + (f"; {failed} failed (re-run to retry; each call is given up "
          f"after {max_attempts_total()} failed attempts in all)" if failed else ""), flush=True)
    return failed


def episodes():
    if not os.path.exists(EPISODES):
        raise SystemExit("pipeline: no work/episodes.jsonl; run `python3 ccusage.py extract` first")
    return cc.jl(EPISODES)


def continuations():
    """Session id -> the compacted conversation it continues (work/continuations.jsonl, from the fulltext step)."""
    return {c["session"]: c for c in jl(CONTINUATIONS)}


def continuation_context(c):
    """The task judge's context line for the first part of a session that continues a compacted conversation."""
    return ("This session continues an earlier conversation that was compacted: the coding agent summarised it and "
            "carried on from the summary. Summary of the earlier conversation:\n<<<\n" + c["summary"] + "\n>>>")


def summary_ask_line(summary):
    """The ask line of a task that may carry on a compacted conversation (new_ask false, no new ask before it in the
    session): says what the text is (the coding agent's summary of an earlier session, not the researcher's words), and
    whether the summary is cut (at a line break)."""
    cut = summary if len(summary) <= SUMMARY_ASK_CAP else summary[:max(summary.rfind("\n", 0, SUMMARY_ASK_CAP), SUMMARY_ASK_CAP // 2)]
    shown = "in full" if cut == summary else f"its first {len(cut):,} of {len(summary):,} characters (it stops mid-summary)"
    return ("This session continues an earlier session, which was compacted. This task may carry on work asked for there. "
            "Below is the coding agent's summary of the earlier session, written by the agent, not the researcher; "
            f"shown {shown}.\n<<<\n" + cut
            + ("" if cut == summary else "\n[summary cut here]") + "\n>>>")


def need_fulltext():
    """The judges need transcripts stored as pieces and the list of continued sessions; older work folders lack them."""
    if not os.path.exists(CONTINUATIONS) or not os.path.exists(SESSION_INFO) or any("pieces" not in x for x in jl(FULLTEXT)):
        raise SystemExit("work/fulltext.jsonl is from an older kit version: run `python3 pipeline.py fulltext` first "
                         "(it reads the logs again; no judge calls)")


def texts():
    return {x["id"]: x["text"] for x in jl(FULLTEXT)}


def load_snapshot():
    """Read transcripts no further than extraction did (work/snapshot.json), so live sessions cannot add text."""
    p = os.path.join(W, "snapshot.json")
    if os.path.exists(p):
        cc.SNAPSHOT.update(json.load(open(p)))


def head_tail(s, cap):
    return s if len(s) <= cap else s[:cap // 2] + f"\n\n[… {len(s) - cap} characters left out …]\n\n" + s[-cap // 2:]


# ---------------------------------------------------------------- taxonomy and prompts

def taxonomy_text():
    """The judges' taxonomy: taxonomy_onet_ext.md from the first category heading down (its header is not shown)."""
    with open(TAXONOMY, encoding="utf-8") as fh:
        return "## 1. Decide" + fh.read().split("\n## 1. Decide", 1)[1]


def onet_codes():
    return re.findall(r"^\*\*(\d\.\d\.\d+) ", taxonomy_text(), re.M) + ["0"]


def onet_names():
    return dict(re.findall(r"^\*\*(\d\.\d\.\d+) ([^*]+?)\.?\*\*", taxonomy_text(), re.M))


def judge_prompt(name):
    """A judge's system prompt from judges/<name>.md: comments removed, taxonomy filled in."""
    with open(os.path.join(JUDGES, name + ".md"), encoding="utf-8") as fh:
        text = re.sub(r"<!--.*?-->\n?", "", fh.read(), flags=re.S)   # provenance comments are for people, not the judge
    return text.replace("{{TAXONOMY}}", taxonomy_text().strip()).strip()


def task_schema(subagent):
    codes = onet_codes()
    props = {"first_turn": {"type": "integer"}, "continues_previous": {"type": "boolean"}, "new_ask": {"type": "boolean"},
             "title": {"type": "string"}, "onet_task": {"type": "string", "enum": codes},
             "zero_reason": {"type": "string", "enum": ZERO_REASONS}, "rationale": {"type": "string"}}
    if subagent:   # whether the task serves its launcher's task
        props["part_of_parent_task"] = {"type": "boolean"}
    item = {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}
    return {"type": "object", "additionalProperties": False, "required": ["tasks"],
            "properties": {"tasks": {"type": "array", "items": item}}}


REWORKED = ["none", "fixed", "replaced", "dropped"]
ARTEFACTS = ["writeup", "commit_pushed", "pr_opened", "pr_merged", "figure", "data_published", "message_posted"]
FINISHED_LATER_KINDS = ["none", "debugging", "waiting", "interrupted", "sidequest", "other"]   # why work finished in a later task (2026-11-26)
EVIDENCE_KINDS = ["built_on", "accepted", "artefact", "corrected", "redone", "discarded", "not_referred"]
VERDICT_PROPS = {"completed": {"type": "string", "enum": ["yes", "no", "unclear"]},
                 "finished_in": {"type": "string"},
                 "finished_later_kind": {"type": "string", "enum": FINISHED_LATER_KINDS},
                 "correction_tasks_before_finish": {"type": "array", "items": {"type": "string"}},
                 "correction_tasks_after_finish": {"type": "array", "items": {"type": "string"}},
                 "lasting": {"type": "string", "enum": ["lasting", "replaced", "no_signal"]},
                 "evidence": {"type": "string", "enum": EVIDENCE_KINDS}, "built_on": {"type": "boolean"},
                 "reworked": {"type": "string", "enum": REWORKED},
                 "artefacts": {"type": "array", "items": {"type": "string", "enum": ARTEFACTS}},
                 "continued": {"type": "boolean"}, "iterated_on": {"type": "boolean"},
                 "evidence_tasks": {"type": "array", "items": {"type": "string"}},
                 "rationale": {"type": "string"}}
LASTING1_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdicts"],
                   "properties": {"verdicts": {"type": "array", "items": {
                       "type": "object", "additionalProperties": False,
                       "required": ["task_id"] + list(VERDICT_PROPS) + ["unsure"],
                       "properties": dict({"task_id": {"type": "string"}}, **VERDICT_PROPS, unsure={"type": "boolean"})}}}}
LASTING2_SCHEMA = {"type": "object", "additionalProperties": False, "required": list(VERDICT_PROPS), "properties": VERDICT_PROPS}



# ---------------------------------------------------------------- transcripts

SKILL_TEXT_START, SKILL_CAP = "Base directory for this skill", 1_500   # the instructions Claude Code adds when a skill is used: always capped (2026-11-26)
LAUNCHER_LABEL = "LAUNCHING AGENT: "
HANDBACK_LABELS = ("TOOL SubagentHandback: ", "TOOL SubagentHandback #")          # a sub-agent's final report, sent as a tool call (newer Claude Code): never cut (2026-11-26)
LAUNCH_TOOLS = ("Agent", "Task")                     # tools that launch a sub-agent; their result is its final report
PIECE_RESULT_CAP, PIECE_INPUT_CAP = 20_000, 20_000   # stored pieces: looser caps, so the task block can choose (head 90%)
SUMMARY_CAP, SUMMARY_ASK_CAP = 30_000, 8_000         # compaction summary: for the task judge (whole, so far); opening for the questions
COMPACTED = "[the conversation was compacted here] SUMMARY: "


INJECTED_LABELS = {
    "scheduled": "SCHEDULED PROMPT (sent automatically on a schedule, not typed by the researcher in this turn): ",
    "peer": "MESSAGE FROM ANOTHER AGENT OR SESSION (not typed by the researcher): ",
    "injected": "ADDED BY THE CODING TOOL (not typed by the researcher): ",
    "other_person": "MESSAGE FROM ANOTHER PERSON IN THE THREAD (not the researcher): ",   # Claude Tag (2026-11-27)
}


# Conversation-only sessions (Claude Tag threads, slack_adapter.py; judges/merge/11_conversation_only.draft.md, 2026-11-27):
# only the Slack messages are visible, not the agent's tool calls. Their session ids start with "s".
CONVO_HEADER = (
    "This session is a conversation with Claude in a Slack thread. Only the messages are visible: the researcher's, "
    "Claude's replies, and other people's messages (marked as such, often redacted). Claude's own work (its tool calls, "
    "the commands it ran, the files it changed and what came back) is not in this log. Judge from what the messages show, "
    "and do not assume work happened, or did not happen, beyond what they say.\n"
    "Messages marked \"[progress note, edited in place by Claude Tag]\" are status lines Claude updates while it works; "
    "they are not replies. Claude may reply under two names in one thread; treat every reply from Claude as the same agent. "
    "A message from another person in the thread is not the researcher: it is neither the ask nor the researcher stepping in. "
    "Turn headers give the time from the researcher's message to Claude's last reply; Claude replies when it has finished, "
    "so this is roughly its working time. There are no tool counts.")
# not asked: no tool results (2026-11-27). intervention_reasons is asked since 2026-12-07 (Rieke): it is judged from the
# person's message and the agent's replies around it, which a thread has; see its CONVO_ADDED note
NOT_FOR_CONVO = {"report_accuracy", "consequential_actions"}
CONVO_ADDED = {   # added to the installed question for conversation-only tasks: (insert after this text, the addition)
    "autonomy": ("came next counts as stepping in.",   # the end of "A correction in what came next ..." (wrapped)
                 "\nHere only the conversation is visible: whether the agent handled surprises itself is known only from what "
                 "it reports."),
    "human_time": (None,
                   "The deliverable is known only from the messages: what was asked and what Claude says it produced or "
                   "answered. Estimate for the deliverable as described. If Claude's description is too thin to tell what was "
                   "produced, estimate for what was asked and say so in the rationale.\n\n"),
    "intervention_reasons": ("earlier work was wrong, that counts.",
                             "\nHere only the conversation is visible: what the agent did is known only from its replies in the "
                             "thread. Decide the gate and the leaf from the messages. When they show a mistake but not what kind, "
                             "pick the general S code of the branch that fits best. Messages from other people in the thread are "
                             "not the person's and are not listed."),
    "interventions": ("Rules:\n",
                      "- Messages from other people in the thread are not labelled. A progress note is not the agent's turn: "
                      "read Claude's last real reply before the message.\n"),
}
CONVO_OUTCOME = ("CONVERSATION ONLY: this target is a Slack thread with Claude; its tool calls and results are not in this "
                 "log. For its completion, read the signal \"what the tool results show ran, passed, failed or was produced\" "
                 "as \"what the messages show ran, passed, failed or was produced: output, files or links Claude posted in "
                 "the thread\", and check a simple answer against what the messages show.")


def conversation_only(session):
    """Whether a session (full id or the 8-character unit) is conversation only: a Claude Tag thread."""
    return str(session or "").startswith("s")


def convo_question(q, text):
    """The question as asked on a conversation-only task: the installed text with its addition (CONVO_ADDED)."""
    if q not in CONVO_ADDED:
        return text
    after, add = CONVO_ADDED[q]
    if after is None:   # before the answer line
        i = text.rindex("\nanswer:") + 1
        return text[:i] + add + text[i:]
    i = text.index(after) + len(after)
    return text[:i] + add + text[i:]


def injected_kind(r):
    """[kind, label] for text in a user record the person did not type (isMeta)."""
    o = r.get("origin")
    k = o.get("kind") if isinstance(o, dict) else None
    kind = ("scheduled" if r.get("turnOrigin") == "scheduled" else
            "other_person" if k == "other_person" else
            "peer" if r.get("turnOrigin") == "peer" or k in ("peer", "coordinator") else "injected")   # queued ones too (cc.with_queued)
    return [kind, INJECTED_LABELS[kind]]


NOTICE_LABEL = "NOTICE FROM THE CODING TOOL (not written by the agent): "


def not_typed(r, text):
    """A user record the person did not type although it is not marked isMeta: a background task notification (origin
    task-notification, or text in a <task-notification> tag). Until 2026-11-26 these were shown as the person's words
    (about half of all USER pieces in one person's logs)."""
    o = r.get("origin")
    return (isinstance(o, dict) and o.get("kind") == "task-notification") or text.lstrip().startswith("<task-notification>")


SCRUB_MARGIN = 20_000   # longer than any key: a private key block is a few thousand characters


def scrub_clip(s, head, tail):
    """s with secrets replaced, then cut to head and tail. The filter runs before the cut, because a key cut in two is
    not recognised (2026-12-15); but only on what can be kept plus a margin past each cut, so a 5 MB tool result costs
    no more than a 60 KB one."""
    return cc.clip(scrub(cc.clip(s, head + SCRUB_MARGIN, tail + SCRUB_MARGIN)), head, tail)


def turn_pieces(records):
    """A transcript as pieces [kind, label, body], in time order. kind: user (text the person typed), agent, tool (a
    tool call; body = its input), result (a tool result), report (the result of a sub-agent launch), summary (a
    compaction summary the coding agent wrote, marked as such), and, for text in a user record that the person did not
    type (isMeta, 2026-11-25), scheduled (a prompt sent on a schedule), peer (a message from another agent or session)
    or injected (anything else the coding tool adds: skill text, command notices, image notes, hook messages, Codex's
    AGENTS.md and environment context). Tool inputs and results are clipped loosely (head and tail); text is kept
    whole."""
    out, names, number, source = [], {}, {}, {}
    for r in sorted((r for r in records if r.get("timestamp") and r.get("type") in ("user", "assistant")), key=lambda r: r["timestamp"]):
        c = (r.get("message") or {}).get("content")
        for b in c if isinstance(c, list) else [{"type": "text", "text": c or ""}]:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and (b.get("text") or "").strip():
                if r.get("isCompactSummary"):
                    out.append(["summary", COMPACTED, b["text"].strip()])
                elif r["type"] == "user" and (r.get("isMeta") or not_typed(r, b["text"])):
                    out.append([*injected_kind(r), b["text"].strip()])
                elif r["type"] == "assistant" and (r.get("isApiErrorMessage") or (r.get("message") or {}).get("model") == "<synthetic>"):
                    out.append(["injected", NOTICE_LABEL, b["text"].strip()])   # a notice from the coding tool, not the agent (2026-11-26)
                else:
                    out.append(["user", "USER: ", b["text"].strip()] if r["type"] == "user" else ["agent", "ASSISTANT: ", b["text"].strip()])
            elif b.get("type") == "tool_use":
                names[b.get("id")] = b.get("name")
                number[b.get("id")] = len(number) + 1   # calls and results numbered alike, so parallel calls can be paired (2026-11-26)
                source[b.get("id")] = secret_source(b.get("name"), b.get("input"))   # a credentials file or command: left out whole
                body = drop_binary(json.dumps(without_secret_source(b.get("input") or {}, source[b.get("id")]), ensure_ascii=False))
                out.append(["tool", f"TOOL {b.get('name')} #{number[b.get('id')]}: ", scrub_clip(body, PIECE_INPUT_CAP * 9 // 10, PIECE_INPUT_CAP // 10)])
            elif b.get("type") == "image":   # a pasted image: the judges are told it was there (2026-11-26)
                out.append([*(injected_kind(r) if r.get("isMeta") else ["user", "USER: "]), IMAGE_NOTE])
            elif b.get("type") == "tool_result":
                kind_ = source.get(b.get("tool_use_id"))
                x = ((NOT_SHOWN_FILE if kind_ == "file" else NOT_SHOWN_OUTPUT) if kind_ and not b.get("is_error") and result_text(b.get("content")).strip()
                     else drop_binary(result_text(b.get("content"))))
                kind = "report" if names.get(b.get("tool_use_id")) in LAUNCH_TOOLS else "result"
                k_ = number.get(b.get("tool_use_id"))
                tag = f" #{k_}" if k_ else ""
                out.append([kind, f"RESULT{tag} (error): " if b.get("is_error") else f"RESULT{tag}: ",
                            scrub_clip(x, PIECE_RESULT_CAP * 9 // 10, PIECE_RESULT_CAP // 10)])
    return out


IMAGE_NOTE = "[an image was attached here; it is not shown]"
BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{3000,}")


def result_text(x):
    """A tool result as text: its text blocks, with an image as a note (until 2026-11-26 the whole block list was
    stored as JSON, so a screenshot reached the judges as up to 20,000 characters of base64)."""
    if isinstance(x, str):
        return x
    if not isinstance(x, list):
        return json.dumps(x or "", ensure_ascii=False)
    parts = []
    for y in x:
        if isinstance(y, dict) and y.get("type") == "text":
            parts.append(y.get("text") or "")
        elif isinstance(y, dict) and y.get("type") == "image":
            parts.append("[image returned by the tool; not shown]")
        else:
            parts.append(json.dumps(y, ensure_ascii=False))
    return "\n".join(parts)


def is_base64(run):
    """A long run that looks like base64: upper and lower case letters and digits mixed (not one repeated letter)."""
    return bool(re.search(r"[A-Z]", run) and re.search(r"[a-z]", run) and re.search(r"[0-9]", run))


def drop_binary(s):
    """Long runs of base64 (encoded files or images inside tool input or output) as a note (2026-11-26)."""
    if len(s) < 3000:
        return s
    return BASE64_RUN.sub(lambda m: f"[{len(m.group())} characters of base64 data left out]" if is_base64(m.group()) else m.group(), s)


def render_pieces(pieces):
    """The pieces as the task judge (and the older judges) see them: tool inputs and results with the team analysis's
    caps; text the coding tool added (skill text, command notices, Codex context) is capped like a tool result. Gives the same text as rendering the records directly, since the stored caps are looser."""
    caps = {"tool": (INPUT_CAP, 300), "result": (RESULT_CAP, 400), "report": (RESULT_CAP, 400), "injected": (RESULT_CAP, 400)}
    return "\n".join(lab + (cc.clip(body, *caps[k]) if k in caps else body) for k, lab, body in pieces)


def render_records(records):
    """A transcript as the full-text judges see it: every user and assistant text block, every tool call (input capped)
    and every tool result (capped, head and tail), in time order."""
    return render_pieces(turn_pieces(records))


def text_of_record(r):
    c = (r.get("message") or {}).get("content")
    return (c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))).strip()


def continuation_of(raw, first_ts, owner, sid=None):
    """If a session opens with a compaction (a compact_boundary record before its first turn), the earlier conversation
    it continues: the summary, how it was compacted, and the parent session (the file that first holds the message the
    boundary points back to, logicalParentUuid; None when that is the session itself). None otherwise. owner: uuid ->
    (session, timestamp), first copy wins. The latest compaction before the first turn counts, with the summary written
    after it (until 2026-11-26 the first one in the file, which for a long session was weeks old)."""
    bs = [(i, r) for i, r in enumerate(raw) if r.get("type") == "system" and r.get("subtype") == "compact_boundary"
          and (r.get("timestamp") or "~") < first_ts]
    if not bs:
        return None
    i, b = bs[-1]
    summ = next((text_of_record(r) for r in raw[i:] if r.get("isCompactSummary")), "")
    parent, parent_ts = owner.get(b.get("logicalParentUuid"), (None, None))
    if sid and parent == sid:
        parent, parent_ts = None, None
    return dict(parent_session=parent, parent_ts=parent_ts, trigger=(b.get("compactMetadata") or {}).get("trigger"),
                summary_chars=len(summ), summary=clip_note(summ, SUMMARY_CAP))


def transcript_roots():
    """Where the fulltext step reads transcripts: ccusage's roots, plus any converted Codex folder (codex_projects) the
    extraction snapshot points to. Without this, a fulltext step run without CCUSAGE_CODEX_DIR (or from another work
    folder than the extraction) found no Codex transcripts and stored their turns empty (found 2026-11-25)."""
    rs = list(cc.roots())
    cx = os.path.join(cc.WORK, "codex_projects")
    if os.path.isdir(cx) and cx not in rs:
        rs.append(cx)
    for p in cc.SNAPSHOT or {}:
        i = p.find(os.sep + "codex_projects" + os.sep)
        if i >= 0 and p[:i + len("codex_projects") + 1] not in rs:
            rs.append(p[:i + len("codex_projects") + 1])
    return rs


def step_fulltext():
    """work/fulltext.jsonl: for every session turn, the transcript it covers; work/continuations.jsonl: the sessions that
    continue a compacted conversation, with its summary and parent session. Sub-agent transcripts are read in the
    subagents step. Same roots and first-copy-wins de-duplication as extract."""
    load_snapshot()
    eps = episodes()
    by = collections.defaultdict(list)
    for e in eps:
        by[e["session"]].append(e)
    out, conts, info = {}, {}, {}
    for root in transcript_roots():
        seen, owner = set(), {}   # one set per root, as extract does
        files = [p for p in cc.main_files(root) if not cc.SNAPSHOT or p in cc.SNAPSHOT]
        for path in files:   # who holds each message first (a fork or a resumed session replays its parent's records)
            sid = os.path.basename(path)[:-6]
            for r in cc.read_transcript(path):   # only the ids are kept: holding every file's records took gigabytes (2026-11-27)
                if r.get("uuid") and r["uuid"] not in owner:
                    owner[r["uuid"]] = (sid, r.get("timestamp"))
        for path in files:
            sid = os.path.basename(path)[:-6]
            raw = cc.read_transcript(path)   # read a second time, one file at a time
            recs = cc.dedupe(raw, seen)
            se = by.get(sid)
            if not se:
                continue
            c = continuation_of(raw, min(e["ts"] for e in se), owner, sid)
            if c:
                conts[sid] = dict(session=sid, **c)
            cwd = collections.Counter(r["cwd"] for r in recs if r.get("cwd")).most_common(1)
            info[sid] = dict(session=sid, project=os.path.basename(os.path.normpath(cwd[0][0])) if cwd else None)
            bounds = sorted((cc.P(e["ts"]), e["id"]) for e in se)
            groups, k = collections.defaultdict(list), 0
            for r in sorted((r for r in recs if r.get("timestamp") and r.get("type") in ("user", "assistant")), key=lambda r: r["timestamp"]):
                t = cc.P(r["timestamp"])
                while k < len(bounds) and t >= bounds[k][0]:
                    k += 1
                if k == len(bounds) and t > bounds[-1][0] and cc.turn_initiator(r, cc.text_of((r.get("message") or {}).get("content"))):
                    break   # a turn after the window (or the snapshot) starts: the last turn ends here (until 2026-11-26 it took in the rest of the file)
                if k:
                    groups[bounds[k - 1][1]].append(r)
            out.update({i: turn_pieces(g) for i, g in groups.items()})
    missing = collections.Counter(e["session"] for e in eps if not out.get(e["id"]))
    if missing:
        print(f"fulltext: WARNING: {sum(missing.values())} turn(s) in {len(missing)} session(s) have no transcript: their log files "
              f"were not found under {', '.join(transcript_roots())}. The judges would see these turns empty. For Codex logs, "
              f"run extract with CCUSAGE_CODEX_DIR set, in the same work folder or one the snapshot points to.", flush=True)
    with open(FULLTEXT, "w") as fh:
        for e in eps:
            p = out.get(e["id"], [])
            fh.write(json.dumps(dict(id=e["id"], text=cc.clip(render_pieces(p), EPISODE_CAP, 4000), pieces=p)) + "\n")
    with open(CONTINUATIONS, "w") as fh:
        for c in conts.values():
            fh.write(json.dumps(c) + "\n")
    with open(SESSION_INFO, "w") as fh:
        for x in info.values():
            fh.write(json.dumps(x) + "\n")
    print(f"fulltext: {len(out)}/{len(eps)} turns, {sum(len(render_pieces(v)) for v in out.values()) / 1e6:.1f} M characters before the per-turn cap")
    print(f"fulltext: {len(conts)} of {len(by)} session(s) continue a compacted conversation "
          f"({sum(1 for c in conts.values() if c['parent_session'])} with the parent session found)")
    if len(out) < len(eps):
        print(f"fulltext: warning: {len(eps) - len(out)} turn(s) have no transcript; the judge sees only their prompt text")


def _starts_turn(r):
    """In a sub-agent transcript: a user message with text and no tool result (its instruction, or a later message from
    its launcher). Text the harness injects (isMeta: system reminders, page context, hook output) starts no turn,
    unless it carries a message from another agent (origin peer or coordinator). Checked on the team's logs, 2026-11-19."""
    if r.get("type") != "user" or r.get("isCompactSummary"):   # a compaction is not a message from the launcher (2026-11-26)
        return False
    o = r.get("origin")
    if r.get("isMeta") and (o.get("kind") if isinstance(o, dict) else None) not in ("peer", "coordinator"):
        return False
    c = (r.get("message") or {}).get("content")
    if isinstance(c, str):
        return bool(c.strip())
    blocks = [b for b in c or [] if isinstance(b, dict)]
    return any(b.get("type") == "text" and (b.get("text") or "").strip() for b in blocks) and \
        not any(b.get("type") == "tool_result" for b in blocks)


def subagent_turns(a):
    """A sub-agent run cut into turns shaped like session episodes: the first starts with its instruction, later ones
    with further messages from its launcher. The run's working time, tokens and cost are shared out by each turn's
    share of the run's wall-clock span."""
    if not a.get("path") or not os.path.exists(a["path"]):
        return []
    ev = sorted((r for r in cc.read_transcript(a["path"]) if r.get("timestamp") and r.get("type") in ("user", "assistant")), key=lambda r: r["timestamp"])
    if not ev:
        return []
    starts = [i for i, r in enumerate(ev) if _starts_turn(r)] or [0]
    if starts[0] != 0:
        starts = [0] + starts
    t_first, t_last = cc.P(ev[0]["timestamp"]), cc.P(ev[-1]["timestamp"])
    total = (t_last - t_first).total_seconds()
    out = []
    for k, i in enumerate(starts):
        sl = ev[i:starts[k + 1] if k + 1 < len(starts) else len(ev)]
        t0, t1 = cc.P(sl[0]["timestamp"]), cc.P(sl[-1]["timestamp"])
        share = (t1 - t0).total_seconds() / total if total > 0 else (1.0 if k == 0 else 0.0)
        tools, edited, errors, launches, last = collections.Counter(), set(), 0, 0, ""
        models, mids = collections.Counter(), set()
        for r in sl:
            m = r.get("message") or {}
            if r["type"] == "assistant" and cc.real_model(m.get("model")) and (m.get("id") or r.get("requestId")) not in mids:
                mids.add(m.get("id") or r.get("requestId"))
                models[m["model"]] += (m.get("usage") or {}).get("output_tokens", 0) or 0
            c = (r.get("message") or {}).get("content")
            for b in c if isinstance(c, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    tools[b.get("name")] += 1
                    launches += b.get("name") in ("Agent", "Task")
                    if b.get("name") in ("Edit", "Write", "NotebookEdit") and (b.get("input") or {}).get("file_path"):
                        edited.add(os.path.basename(str(b["input"]["file_path"])))
                elif b.get("type") == "tool_result" and b.get("is_error"):
                    errors += 1
            if r["type"] == "assistant" and cc.text_of(c).strip():
                last = cc.text_of(c)
        w = a["working_h"] * share
        out.append(dict(id=f"{a['id']}-{k:03d}", session=a["id"], ts=t0.isoformat(), initiator="agent",
                        prompt=cc.text_of((sl[0].get("message") or {}).get("content")),
                        main_h=w, sub_h=0.0, main_split=dict(working=w, waiting_jobs=0.0, waiting_you=0.0, idle=0.0),
                        sub_split=dict(working=0.0, waiting_jobs=0.0, waiting_you=0.0, idle=0.0),
                        spans=[[t0.isoformat(), t1.isoformat()]], out_tok=round(a["out_tok"] * share), cost=a["cost"] * share,
                        tool_counts=dict(tools), tool_errors=errors, interrupts=sum("[Request interrupted" in cc.text_of((r.get("message") or {}).get("content")) for r in sl),
                        subagents=launches, edited=sorted(edited), agent_tail=cc.tail(last, 400), models=dict(models),
                        text=cc.clip(render_pieces(pc := turn_pieces(sl)), EPISODE_CAP, 4000), pieces=pc))
    return out


def all_subagent_turns(agents):
    load_snapshot()
    return {a["id"]: subagent_turns(a) for a in agents}


# ---------------------------------------------------------------- task judge (sessions and sub-agent runs)

STARTED_BY = {"script": "a script, not the researcher", "schedule": "a schedule, not the researcher",
              "agent": "another agent, not the researcher"}


def render_turns(chunk, context, tx, subagent):
    out = [context + "\n"]
    for n, e in enumerate(chunk, 1):
        tc = ", ".join(f"{k}×{v}" for k, v in sorted(e["tool_counts"].items(), key=lambda x: -x[1]))
        who = "" if subagent or e.get("initiator", "person") == "person" else f"; started by: {STARTED_BY[e['initiator']]}"
        out.append(f"### Turn {n} — {e['ts'][:16]}Z — agent {e['main_h']*60:.0f} min main + {e['sub_h']*60:.0f} min "
                   f"subagents ({e['subagents']}); tools: {tc or 'none'}; tool errors: {e['tool_errors']}; "
                   f"interrupts: {e['interrupts']}{who}\n" + (e.get("text") or tx.get(e["id"]) or f"USER: {e['prompt']}"))
    return "\n\n".join(out)


def plan_chunks(se, tx):
    """Split one unit's turns into judge calls: at most episodes_per_call turns and about BUDGET_CHARS of transcript."""
    plans, cur, size = [], [], 0
    for e in se:
        n = len(e.get("text") or tx.get(e["id"], "")) + 400
        if cur and (len(cur) >= cc.CHUNK or size + n > BUDGET_CHARS):
            plans.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += n
    if cur:
        plans.append(cur)
    return plans


def check_answer(item, props, what):
    """Raise (so the call is retried) when an answer holds a value its schema does not allow: a value off an enum list, a
    yes/no that is not true or false, or a list item off its list. The schema is not enforced in "tool" answer mode, and
    such values stopped exports at the privacy check (2026-11-27, 2026-11-30). An empty string where a list belongs is
    taken as an empty list (stage 2 writes '' for no artefacts now and then). The one-question judges check their
    answers in parse_answer."""
    for k, p in props.items():
        if "enum" not in p and p.get("type") != "boolean" and "enum" not in (p.get("items") or {}):
            continue
        if k not in item:
            raise RuntimeError(f"{what}: no {k}")
        v = item[k]
        if p.get("type") == "array":
            if v in ("", None):
                item[k] = v = []
            if not isinstance(v, list) or any(x not in p["items"]["enum"] for x in v):
                raise RuntimeError(f"{what}: {k} {str(v)[:60]!r} not allowed")
        elif p.get("type") == "boolean" and not isinstance(v, bool):
            raise RuntimeError(f"{what}: {k} {str(v)[:60]!r} is not true or false")
        elif "enum" in p and v not in p["enum"]:
            raise RuntimeError(f"{what}: {k} {str(v)[:60]!r} not allowed")


def fix_tasks(tasks, n, subagent=False, first_part=True):
    """Tasks as a contiguous cover of turns 1..n, starting at 1 (the judge may leave gaps or repeat a start), with the
    label rules the prompt states: continues_previous only on the first task, never together with new_ask; a
    zero_reason only for code "0"; and the first task of a sub-agent run is a new ask only if it was handed off whole
    (new_ask = not part_of_parent_task, trusting the more specific label)."""
    out = []
    for t in sorted(tasks, key=lambda t: t["first_turn"]):
        f = min(max(t["first_turn"], 1), n)
        if out and f <= out[-1]["first_turn"]:
            continue
        out.append(dict(t, first_turn=f))
    if not out:
        return []
    out[0]["first_turn"] = 1
    for i, t in enumerate(out):
        t["last_turn"] = out[i + 1]["first_turn"] - 1 if i + 1 < len(out) else n
        t["continues_previous"] = bool(t["continues_previous"]) and i == 0
        if t["continues_previous"]:
            t["new_ask"] = False
        if t["onet_task"] != "0":
            t["zero_reason"] = "none"
    if subagent and first_part and not out[0]["continues_previous"]:
        out[0]["new_ask"] = not out[0].get("part_of_parent_task", True)
    return out


def task_context(t):
    """How a previous task is named in a context line: title and task code with its name."""
    name = onet_names().get(t["onet_task"], "no matching task")
    return f"{t['title']} (task {t['onet_task']}, {name})"


def judge_units(units, out_path, subagent, context_of, label):
    """Run the task judge over units (session id or sub-agent record id -> its turns). A unit's calls run in order: each
    gets the previous call's last task (title and code) as context, and the start of the previous call's last turn (its
    prompt, up to PREV_PROMPT_CAP characters), so the judge can tell whether the first turn asks for something new.
    Calls made with an earlier version of the task judge, or whose input changed (sig), are dropped and made again.
    CCUSAGE_TASK_UNITS (comma-separated unit id prefixes) judges only those units and leaves the others as they are."""
    import hashlib
    tx = texts() if not subagent else {}
    conts = continuations() if not subagent else {}
    env = [u.strip() for u in os.environ.get("CCUSAGE_TASK_UNITS", "").split(",") if u.strip()]
    keep = lambda uid: not env or any(uid.startswith(u) for u in env)
    plans = [[(f"{uid}:{i}", c) for i, c in enumerate(plan_chunks(se, tx))] for uid, se in units.items() if se]
    want = {k: c for plan in plans for k, c in plan}
    first_ctx = lambda key: continuation_context(conts[key.rsplit(":", 1)[0]]) if key.endswith(":0") and key.rsplit(":", 1)[0] in conts else ""
    convo = lambda key: CONVO_HEADER + "\n" if not subagent and conversation_only(key) else ""
    sig = lambda key: hashlib.sha256((convo(key) + first_ctx(key) + render_turns(want[key], "", tx, subagent)).encode()).hexdigest()[:16]

    def still_good(r):
        c = want.get(r["key"])
        if c is None or [e["id"] for e in c] != r["episode_ids"] or r.get("v") != TASK_JUDGE_VERSION:
            return False
        if "sig" in r:
            return r["sig"] == sig(r["key"])
        # judged before inputs were signed: still good unless the input now carries something new
        return not first_ctx(r["key"]) and COMPACTED not in render_turns(c, "", tx, subagent)
    old = jl(out_path)
    done = {r["key"]: r for r in old if still_good(r)}
    with open(out_path, "w") as fh:   # drop calls whose turns or input changed; with a unit filter, keep the others
        for r in old:
            if r["key"] in done or not keep(r["key"].rsplit(":", 1)[0]):
                fh.write(json.dumps(r) + "\n")
    supersede(label, [r for r in old if not (r["key"] in done or not keep(r["key"].rsplit(":", 1)[0]))])
    plans = [p for p in plans if keep(p[0][0].rsplit(":", 1)[0])]
    system, schema, lock = judge_prompt("task"), task_schema(subagent), threading.Lock()

    def run_unit(chunks):
        prev, prev_prompt, spent = None, None, 0.0
        for key, chunk in chunks:
            if key in done:   # a part given up in an earlier run has no tasks: the next part starts afresh, as it did then
                prev, prev_prompt = (task_context(done[key]["tasks"][-1]), chunk[-1].get("prompt")) if done[key]["tasks"] else (None, None)
                continue
            uid = key.rsplit(":", 1)[0]
            context = convo(key) + context_of(uid, prev)
            if first_ctx(key):
                context += "\n" + first_ctx(key)
            if prev_prompt:
                context += f"\nThe previous part's last turn began with: {cc.clip(prev_prompt, PREV_PROMPT_CAP)}"

            def once():
                out, cost, u = judge_call(system, schema, render_turns(chunk, context, tx, subagent), usage=True)
                once.chars = len(system) + len(render_turns(chunk, context, tx, subagent))
                tasks = fix_tasks(out["tasks"], len(chunk), subagent, key.endswith(":0"))
                if not tasks:
                    raise RuntimeError("empty task list")
                for t in tasks:
                    check_answer(t, schema["properties"]["tasks"]["items"]["properties"], f"task judge on {key}")
                return tasks, cost, u
            try:
                tasks, cost, u = with_retries(once, f"task judge on {key}", f"tasks:{key}|{sig(key)}")
            except GaveUp as ex:   # recorded as failed: its turns are left out of the tasks; the next part starts afresh
                print(f"{label}: {ex}; its {len(chunk)} turn(s) are left out", flush=True)
                append(out_path, lock, dict(key=key, v=TASK_JUDGE_VERSION, sig=sig(key), failed=True, not_judged=ex.why,
                                            episode_ids=[e["id"] for e in chunk], tasks=[], cost=0.0))
                prev, prev_prompt = None, None
                continue
            append(out_path, lock, dict(key=key, v=TASK_JUDGE_VERSION, sig=sig(key), **judged_by(), episode_ids=[e["id"] for e in chunk], tasks=tasks, cost=cost,
                                        chars=getattr(once, "chars", None),
                                        tokens={k: u.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                                         "cache_read_input_tokens", "output_tokens")}))
            prev, prev_prompt, spent = task_context(tasks[-1]), chunk[-1].get("prompt"), spent + cost
        return spent

    todo = sum(1 for p in plans for k, _ in p if k not in done)
    print(f"{label}: {todo} call(s) to make with {judge_model()} ({cc.JUDGE_EFFORT}); already done: {len(done)}", flush=True)
    return run_parallel(run_unit, plans, cc.CFG["judge"]["parallel_calls"], label)


def session_units():
    by = collections.defaultdict(list)
    for e in episodes():
        by[e["session"]].append(e)
    return dict(by)


def step_tasks():
    if not os.path.exists(FULLTEXT):
        step_fulltext()
    need_fulltext()
    ctx = lambda uid, prev: f"Context — previous part of this session ended with task: {prev or '(none; session start)'}"
    if judge_units(session_units(), JUDGED_TASKS, False, ctx, "tasks"):
        raise SystemExit("tasks: some sessions are not judged yet; run again before the later steps")
    gone = collections.Counter(not_judged_turns().values())
    if gone:
        print(f"tasks: {sum(gone.values())} turn(s) are not judged and left out of the tasks and of every number: {gone['refusal']} the judge "
              f"model declined to read, {gone['error']} whose calls failed (work/judge_failures.jsonl)", flush=True)
    write_tasks()


def subagent_context(a, task_of_episode, by_agent):
    """What launched a sub-agent run, for the judges."""
    if a["parent_type"] == "main":
        ep = a.get("launch_episode") or a["episode"]
        t = task_of_episode.get(ep)
        line = "Launched by: the main agent of the session" + (f", while working on the task: {task_context(dict(t, onet_task=t['subtask']))}" if t else "")
    elif a["parent_type"] == "agent":
        parent = by_agent.get(a["parent_agent"])
        line = "Launched by: another sub-agent" + (f", whose own instruction began: {cc.clip(parent['prompt'], 2_000)}" if parent else "")
    elif a["parent_type"] == "workflow":
        line = "Launched by: a workflow run started in this session"
    else:
        line = "Launched by: not recorded"
    if a["kind"] == "codex_exec":
        line += "\nThis run is a headless Codex run (codex exec) started from a shell command."
    return line


def step_subagents():
    """Sub-agent runs as tasks (work/agents.jsonl, from extract): one task per run, no judge call. Their labels (task
    code, zero_reason, part_of_parent_task, title) come from the subagent_labels question in the questions step, which
    reads the run's cached task block (2026-11-26; until then the task judge cut and labelled each run)."""
    if not os.path.exists(AGENTS):
        raise SystemExit("subagents: no work/agents.jsonl; re-run `python3 ccusage.py extract` with this kit version")
    write_tasks()


# ---------------------------------------------------------------- tasks: rows

def build_tasks(judged_path, units):
    """Tasks in unit order; a task flagged continues_previous joins the previous task of the same unit, keeping the
    earlier task's labels (it started the task)."""
    turn_ids = {e["id"] for se in units.values() for e in se}
    calls = sorted((r for r in jl(judged_path) if r.get("v") == TASK_JUDGE_VERSION and all(i in turn_ids for i in r["episode_ids"])),
                   key=lambda r: (r["key"].rsplit(":", 1)[0], int(r["key"].rsplit(":", 1)[1])))
    out = []
    for c in calls:
        uid = c["key"].rsplit(":", 1)[0]
        for t in c["tasks"]:
            ids = c["episode_ids"][t["first_turn"] - 1:t["last_turn"]]
            if t["continues_previous"] and out and out[-1]["unit"] == uid:
                out[-1]["episode_ids"] += ids
                continue
            out.append(dict(unit=uid, episode_ids=list(ids), continues_earlier=bool(t["continues_previous"]),
                            **{k: t[k] for k in ("title", "onet_task", "zero_reason", "new_ask", "rationale")},
                            part_of_parent_task=t.get("part_of_parent_task")))
    first = {}
    for t in out:   # the first task of a sub-agent run: a new ask only if handed off whole (also fixes older judge output)
        if t["part_of_parent_task"] is not None and t["unit"] not in first:
            first[t["unit"]] = t
            t["new_ask"] = not t["part_of_parent_task"]
    return out


def _metrics(te, hm):
    tools, models = collections.Counter(), collections.Counter()
    for e in te:
        tools.update(e["tool_counts"])
        models.update(e.get("models") or {})
    ends = [cc.P(b) for e in te for _, b in e["spans"]] or [cc.P(te[-1]["ts"])]
    return dict(start=te[0]["ts"][:16], end=max(ends).isoformat()[:16], last_turn_start=te[-1]["ts"][:16],
                prompts=len(te), follow_ups=len(te) - 1,
                interrupts=sum(e["interrupts"] for e in te),
                agent_min=round(sum(e["main_h"] + e["sub_h"] for e in te) * 60, 1),
                agent_waiting_min=round(sum(e["main_split"]["waiting_jobs"] + e["sub_split"]["waiting_jobs"] for e in te) * 60, 1),
                human_active_min=round(sum(hm.get(e["id"], 0.0) for e in te), 1),
                output_tokens=sum(e["out_tok"] for e in te), cost_usd=round(sum(e["cost"] for e in te), 2),
                tool_calls=sum(tools.values()), tool_errors=sum(e["tool_errors"] for e in te),
                subagents=sum(e["subagents"] for e in te), edited_files=len({f for e in te for f in e["edited"]}),
                model=max(models, key=models.get) if models else None,   # the model that wrote most of the agent's output
                models=dict(models))


PENDING_LABELS = dict(subtask=None, subtask_name=None, subcat=None, bucket=None, extension=None)   # sub-agent task, not labelled yet


def subagent_task(uid, turns_of_run, lab):
    """The one task of a sub-agent run, with the subagent_labels answer when there is one (else labels pending; it is
    taken to serve its launcher's task until labelled). Its first turn is a new ask only if handed off whole."""
    lab = lab or {}
    part = lab.get("part_of_parent_task")
    return dict(unit=uid, episode_ids=[e["id"] for e in turns_of_run], continues_earlier=False, title=lab.get("title"),
                onet_task=lab.get("onet_task"), zero_reason=lab.get("zero_reason"), new_ask=part is False,
                rationale=None, part_of_parent_task=part)


def _labels(code):
    return dict(subtask=code, subtask_name=onet_names().get(code, "No matching task"),
                subcat=code if code == "0" else ".".join(code.split(".")[:2]),
                bucket=CATEGORIES[code.split(".")[0]], extension=code in EXTENSION)


def link_continuations(rows, sess):
    """The first task of a session that continues a compacted conversation gets continues_session (the parent session)
    and, when the task judge said it carries on the work in progress there, continues_task (the parent's task that held
    the last message before the compaction). Tasks are linked, not joined: each stays in its own session."""
    conts = continuations()
    first = {}
    for row in rows:
        if row["kind"] == "session":
            first.setdefault(row["unit"], row)
    for sid, c in conts.items():
        row = first.get(sid[:8])
        if not row or not c.get("parent_session"):
            continue
        row["continues_session"] = c["parent_session"][:8]
        pe = [e for e in sess.get(c["parent_session"], []) if c.get("parent_ts") and e["ts"] <= c["parent_ts"]]
        if pe:   # the parent's task in progress when the conversation was compacted
            last = max(pe, key=lambda e: e["ts"])["id"]
            row["_at_compaction"] = next((x["task_id"] for x in rows if x["kind"] == "session" and last in x["episode_ids"]), None)
            if row.get("_cont"):
                row["continues_task"] = row["_at_compaction"]
    for row in rows:
        row.pop("_cont", None)


def assign_asks(rows):
    """ask_id and ask_first_task on every task. An ask is a task with new_ask true plus the new_ask false tasks after it in
    the same session (or sub-agent run), up to the next new ask. It crosses a session boundary only when the boundary is
    a compaction: the first task of a continued session with new_ask false joins the ask that was in progress in the
    parent session when the conversation was compacted. The first task of a sub-agent run with new_ask false (it serves
    its launcher) joins its launching task's ask. A task with new_ask false and nothing to join (the earlier part is not
    in the data) starts an ask of its own. Ask ids (A0001...) follow the asks' start times."""
    by_id = {r["task_id"]: r for r in rows}
    prev, last = {}, {}
    for r in rows:   # rows are in unit order, each unit's tasks in time order
        prev[r["task_id"]] = last.get((r["kind"], r["unit"]))
        last[(r["kind"], r["unit"])] = r["task_id"]
    first, busy = {}, set()

    def first_of(tid):
        if tid in first:
            return first[tid]
        r = by_id[tid]
        busy.add(tid)
        up = None
        if not r["new_ask"]:
            up = prev[tid] or (r.get("_at_compaction") if r["kind"] == "session" else r.get("parent_task"))
        first[tid] = first_of(up) if up in by_id and up not in busy else tid
        busy.discard(tid)
        return first[tid]
    for r in rows:
        first_of(r["task_id"])
    order = sorted(set(first.values()), key=lambda t: (by_id[t]["start"], t))
    ask = {t: f"A{k:04d}" for k, t in enumerate(order, 1)}
    for r in rows:
        r["ask_first_task"] = first[r["task_id"]]
        r["ask_id"] = ask[first[r["task_id"]]]
        r.pop("_at_compaction", None)


def write_tasks():
    """work/tasks.jsonl (+ .csv) from the task judge's output: session tasks first, then sub-agent tasks, each with its
    parent task (the task that launched the run)."""
    sess = session_units()
    eps = {e["id"]: e for se in sess.values() for e in se}
    hm = human_minutes_all(eps.values())
    agents = jl(AGENTS)
    by_id, by_agent = {a["id"]: a for a in agents}, {a["agent_id"]: a for a in agents}
    sub = all_subagent_turns(agents) if agents else {}
    labels = {x["unit"]: x["value"] for x in jl(QUESTIONS) if x.get("question") == "subagent_labels" and x.get("unit") and x.get("value")}
    turns = dict(eps, **{e["id"]: e for se in sub.values() for e in se})
    rows = []

    def add(r, kind):
        te = [turns[i] for i in r["episode_ids"]]
        tid = f"R{len(rows):04d}"
        a = by_id.get(r["unit"]) if kind == "subagent" else None
        rows.append(dict(task_id=tid, kind=kind, unit=r["unit"][:8] if kind == "session" else r["unit"],
                         session=(a["session"] if a else r["unit"])[:8], initiator=te[0].get("initiator", "person"),
                         parent_task=None, part_of_parent_task=r["part_of_parent_task"], depth=a["depth"] if a else 0,
                         new_ask=r["new_ask"], continues_session=None, continues_task=None,
                         **(_labels(r["onet_task"]) if r["onet_task"] is not None else PENDING_LABELS), zero_reason=r["zero_reason"], title=r["title"],
                         **_metrics(te, hm), rationale=r["rationale"], first_prompt=cc.clip(te[0]["prompt"], 300),
                         episode_ids=r["episode_ids"]))

    for r in build_tasks(JUDGED_TASKS, sess):
        add(r, "session")
        rows[-1]["_cont"] = r.get("continues_earlier", False)
    link_continuations(rows, sess)
    task_of_episode = {i: row["task_id"] for row in rows for i in row["episode_ids"]}
    for uid, se in sub.items():   # one task per sub-agent run (2026-11-26); runs without a readable transcript are left out
        if se:
            add(subagent_task(uid, se, labels.get(uid)), "subagent")
    first_task_of_run = {}
    for row in rows:
        if row["kind"] == "subagent":
            first_task_of_run.setdefault(row["unit"], row["task_id"])
    for row in rows:   # parents: the task that launched each sub-agent run
        if row["kind"] != "subagent":
            continue
        a = by_id[row["unit"]]
        if a["parent_type"] == "agent" and a["parent_agent"] in by_agent:
            row["parent_task"] = first_task_of_run.get(by_agent[a["parent_agent"]]["id"])
        else:   # main agent, workflow or unknown: the session task holding the launch (or the run's start)
            row["parent_task"] = task_of_episode.get(a.get("launch_episode") or a["episode"])
    assign_asks(rows)
    with open(TASKS, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    if rows:
        with open(os.path.join(W, "tasks.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=[k for k in rows[0] if k != "episode_ids"], extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
    n_sub = sum(r["kind"] == "subagent" for r in rows)
    print(f"tasks: {len(rows) - n_sub} session task(s), {n_sub} sub-agent task(s); {len({r['ask_id'] for r in rows})} ask(s), "
          f"{sum(1 for r in rows if r['kind'] == 'session' and r['task_id'] == r['ask_first_task'] and r['initiator'] == 'person')} "
          f"of them started by a person in a session")
    return rows


def task_turns(rows=None):
    """Every task row with its turns (session episodes or sub-agent turns), and the transcript text of each turn."""
    rows = rows if rows is not None else jl(TASKS)
    sess = session_units()
    turns = {e["id"]: e for se in sess.values() for e in se}
    if any(r["kind"] == "subagent" for r in rows):
        turns.update({e["id"]: e for se in all_subagent_turns(jl(AGENTS)).values() for e in se})
    full = {x["id"]: x for x in jl(FULLTEXT)}
    for e in turns.values():
        if "pieces" not in e and e["id"] in full:
            e["pieces"] = full[e["id"]].get("pieces")
    text = lambda e: e.get("text") or full.get(e["id"], {}).get("text") or f"USER: {e['prompt']}"
    return rows, turns, text


# ---------------------------------------------------------------- human active time (METHODS.md section 3)

def by_person(e):
    """Turns a person started. Turns started by a script, a schedule or another agent get no human time."""
    return e.get("initiator", "person") == "person"


def _gaps(eps_in_session):
    """For each turn of one session a person started, in order: (turn, its start, minutes since the agent's last
    activity in the session). The gap is as measured: no cap, no floor, below zero when the message was sent while the
    agent was still working, None for the session's first turn."""
    prev_end = None
    for e in sorted(eps_in_session, key=lambda e: e["ts"]):
        t = cc.P(e["ts"])
        if by_person(e):
            yield e, t, None if prev_end is None else (t - prev_end).total_seconds() / 60
        ends = [cc.P(b) for _, b in e["spans"]]
        prev_end = max(ends) if ends else t


def _human_parts(eps_in_session):
    out = {}
    for e, t, raw in _gaps(eps_in_session):
        g = HUMAN_FLOOR_MIN if raw is None else max(HUMAN_FLOOR_MIN, min(raw, HUMAN_CAP_MIN))
        w = min((e["main_split"]["waiting_you"] + e["sub_split"]["waiting_you"]) * 60, HUMAN_CAP_MIN)
        out[e["id"]] = (g, w, t)
    return out


def human_gaps_raw(eps):
    """The two gaps human active time is built from, as measured (no cap, no floor, no scaling for parallel sessions),
    so that other definitions of human time can be tried on shared data later (the organiser, 2026-11-30). Per turn a person
    started: gap = minutes since the agent's last activity in the same session (None for the session's first turn;
    below zero when the message was sent while the agent was still working); prev_prompt = minutes since the person's
    previous message in any session (None for the first one in the data). Turns nobody typed have neither."""
    by_s = collections.defaultdict(list)
    for e in eps:
        by_s[e["session"]].append(e)
    gap, when = {}, {}
    for se in by_s.values():
        for e, t, raw in _gaps(se):
            gap[e["id"]], when[e["id"]] = raw, t
    order = sorted(when, key=lambda i: when[i])
    prev = {i: (when[i] - when[p]).total_seconds() / 60 for p, i in zip(order, order[1:])}
    return {i: dict(gap=gap[i], prev_prompt=prev.get(i)) for i in when}


def human_minutes_all(eps):
    """Human active minutes per turn: the gap since the agent last finished (capped at 15, at least 1 minute) plus
    in-turn waits on the person (capped). A session's first person turn is charged the gap since the person's previous
    prompt in any session. Per UTC day, overlapping charges of parallel sessions are scaled so each minute counts once."""
    eps = list(eps)
    by_s = collections.defaultdict(list)
    for e in eps:
        by_s[e["session"]].append(e)
    parts = {}
    for se in by_s.values():
        parts.update(_human_parts(se))
    openers = {min(ps, key=lambda e: e["ts"])["id"] for ps in ([e for e in se if by_person(e)] for se in by_s.values()) if ps}
    order = sorted(parts, key=lambda i: parts[i][2])
    for prev, i in zip(order, order[1:]):
        if i in openers:
            _, w, t = parts[i]
            parts[i] = (max(HUMAN_FLOOR_MIN, min((t - parts[prev][2]).total_seconds() / 60, HUMAN_CAP_MIN)), w, t)
    by_day = collections.defaultdict(list)
    for i, (g, _, t) in parts.items():
        by_day[t.date()].append((t - dt.timedelta(minutes=g), t, i))
    out = {e["id"]: 0.0 for e in eps if not by_person(e)}
    for ivs in by_day.values():
        total = sum((b - a).total_seconds() for a, b, _ in ivs)
        union, ca, cb = 0.0, None, None
        for a, b, _ in sorted(ivs):
            if cb is None or a > cb:
                union += (cb - ca).total_seconds() if cb is not None else 0.0
                ca, cb = a, b
            else:
                cb = max(cb, b)
        union += (cb - ca).total_seconds()
        f = union / total if total else 1.0
        for _, _, i in ivs:
            g, w, _ = parts[i]
            out[i] = g * f + w
    return out


# ---------------------------------------------------------------- outcome judge

def _clip_nl(s, n):
    s = (s or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[:n] + " …[cut]"


# ---------------------------------------------------------------- lasting outcome, per ask (judges/lasting.md)

HINT_RULES = [   # (artefact kind, pattern in a shell command)
    ("commit_pushed", r"\bgit\s+(-C\s+\S+\s+)?push\b"),
    ("pr_opened", r"\bgh\s+pr\s+create\b"), ("pr_merged", r"\bgh\s+pr\s+merge\b"),
    ("data_published", r"\b(huggingface-cli\s+upload|hf\s+upload|push_to_hub|gsutil\s+(-m\s+)?cp|gcloud\s+storage\s+cp|aws\s+s3\s+(cp|sync)|wandb\s+artifact)"),
    ("message_posted", r"hooks\.slack\.com|chat\.postMessage"),
    ("figure", r"savefig\(|\.(png|svg|pptx)\b"),
]
DOC_EXT, FIG_EXT = (".md", ".tex", ".pdf", ".docx", ".rst"), (".png", ".svg", ".pptx", ".jpg", ".jpeg")


def artefact_hints(turns):
    """What a target's own tool calls suggest it produced, for the lasting judge to confirm or reject: pushes,
    pull requests, uploads and messages from shell commands; documents and figures from the files written; messages
    from tools whose name says they post one. Returns [kind, short detail] pairs, at most 4 per kind."""
    out, per = [], collections.Counter()

    def add(kind, detail):
        if per[kind] < 4:
            per[kind] += 1
            out.append([kind, detail])
    for e in turns:
        for k, lab, body in e.get("pieces") or []:
            if k != "tool":
                continue
            name = (re.match(r"TOOL (\S+?)(?: #\d+)?: $", lab) or [None, ""])[1]
            try:
                inp = json.loads(body)
            except ValueError:
                inp = {}
            if name == "Bash":
                cmd = str(inp.get("command", "")) if isinstance(inp, dict) else ""
                for kind, pat in HINT_RULES:
                    if re.search(pat, cmd):
                        add(kind, _clip_nl(cmd, 120))
            elif name in ("Write", "Edit", "NotebookEdit") and isinstance(inp, dict) and inp.get("file_path"):
                p = os.path.basename(str(inp["file_path"])).lower()
                if p.endswith(DOC_EXT):
                    add("writeup", p)
                elif p.endswith(FIG_EXT):
                    add("figure", p)
            elif re.search(r"slack|send_message|post_message|create_comment", name, re.I):
                add("message_posted", name)
    return out


def not_judged_turns():
    """Turn id -> why the task judge has no answer for it: "refusal" (the judge model declined its part of the session)
    or "error" (every attempt failed). Such turns are in no task. What they were is unknown, so like the turns of a
    task with no task code they are left out of the report and the share files, and counted as not judged."""
    return {i: r.get("not_judged") or why_failed(f"tasks:{r['key']}|{r.get('sig')}")
            for r in jl(JUDGED_TASKS) if r.get("failed") for i in r["episode_ids"]}


def left_out(rows=None, labels=None):
    """Task ids left out of everything after the task judge (2026-12-01): tasks with no task code ("0": not AI R&D, too
    little evidence, or AI R&D with no matching code), and sub-agent runs launched from a task that is left out, up
    the chain. They get no further judge calls, are not evidence for other tasks' judges, and are not in the report
    or the share files: people use the same account for private things, and the survey asks what share of their work
    the logs hold. labels: sub-agent task id -> a task code not yet written to work/tasks.jsonl."""
    rows = jl(TASKS) if rows is None else rows
    labels = labels or {}
    by = {r["task_id"]: r for r in rows}
    unread = not_judged_turns()   # a run launched in a turn the task judge has no answer for goes with that turn
    orphans = {a["id"] for a in jl(AGENTS) if (a.get("launch_episode") or a.get("episode")) in unread} if unread else set()

    def gone(r, seen):
        if labels.get(r["task_id"], r.get("subtask")) == "0":
            return True
        if r["kind"] == "subagent" and not r.get("parent_task") and r.get("unit") in orphans:
            return True
        p = r.get("parent_task") if r["kind"] == "subagent" else None
        return bool(p and p in by and p not in seen and gone(by[p], seen | {r["task_id"]}))
    return {r["task_id"] for r in rows if gone(r, set())}


def left_out_parts(rows=None):
    """(task ids, turn ids, sub-agent run ids) left out (left_out): the turns of left-out session tasks and the runs of
    left-out sub-agent tasks."""
    rows = jl(TASKS) if rows is None else rows
    gone = left_out(rows)
    return (gone, {i for r in rows if r["task_id"] in gone and r["kind"] == "session" for i in r["episode_ids"]} | set(not_judged_turns()),
            {r["unit"] for r in rows if r["task_id"] in gone and r["kind"] == "subagent"})


def lasting_targets(rows):
    """Who the outcome judge judges: session tasks with research work (not "0"). Sub-agent tasks are not judged: they
    serve their launcher's task."""
    return [r for r in rows if r["kind"] == "session" and r["subtask"] != "0"]


def step_lasting():
    """The outcome judge, in two stages (judges/lasting_stage1.md, lasting_stage2.md), on session tasks: completed in its
    own logs (yes/no/unclear), finished_in (the later task where its unfinished work visibly finished), and whether its
    result lasted. Stage 1: one call per person-day (UTC), at most L1_BATCH targets, each in brief, with the day's and
    the next HORIZON_DAYS days' later tasks as shared, compact evidence (links to the targets marked). Stage 2: one call
    per task, with its full transcript, the turns after it in its session and fuller evidence, for the targets stage 1
    judged not clearly completed (no or unclear, also when it names a task that finished the work), replaced or
    no_signal, or marked unsure, and 1 in L2_AUDIT of the rest as a check. CCUSAGE_LASTING_DAYS (comma-separated dates) judges only
    those days, for tests. CCUSAGE_LASTING_TASKS (comma-separated task ids), for tests: stage 1 is not re-made where it
    has a result, and stage 2 judges just these tasks (whatever stage 1 said), where its input changed."""
    rows, turns, text = task_turns()
    need_fulltext()
    import hashlib
    names = onet_names()
    project = {x["session"][:8]: x.get("project") for x in jl(SESSION_INFO)}
    out_of = output_of_task() if os.path.exists(OUTPUTS) else {}
    if not out_of:
        print("lasting: no outputs yet (run the outputs step first to mark same-output tasks); going on without", flush=True)
    gone = left_out(rows)   # not evidence either, and not in what came next (2026-12-01)
    sess = sorted((r for r in rows if r["kind"] == "session" and r["task_id"] not in gone), key=lambda r: (r["start"], r["task_id"]))
    P = lambda t: cc.P(t + ":00+00:00")
    data_end = max(P(r["end"]) for r in rows)
    files_of = lambda r: sorted({os.path.basename(str(f)) for i in r["episode_ids"] for f in turns[i].get("edited") or []})
    targets = lasting_targets(rows)
    env = {d.strip() for d in os.environ.get("CCUSAGE_LASTING_DAYS", "").split(",") if d.strip()}
    days = collections.defaultdict(list)
    for r in sorted(targets, key=lambda r: (r["start"], r["task_id"])):
        if not env or r["start"][:10] in env:
            days[r["start"][:10]].append(r)

    def links(x, tg):
        """How evidence task x relates to the targets tg: same ask, same output, carried on after a compaction."""
        out = []
        for t in tg:
            if t is x:
                continue
            if x["ask_id"] == t["ask_id"] and x["start"] >= t["start"]:
                out.append(f"same ask as {t['task_id']}")
            if out_of.get(x["task_id"]) and out_of.get(x["task_id"]) == out_of.get(t["task_id"]):
                out.append(f"same output as {t['task_id']}")
            if x.get("continues_task") == t["task_id"]:
                out.append(f"carries on {t['task_id']} after a compaction")
        return out

    def head(r):
        last = r.get("last_turn_start") or r["start"]
        span = f"{r['start']}" + (f", last turn {last[11:]}" if last != r["start"] else "") + f", work until {r['end'][11:]}"
        return (f"[{r['task_id']}] {span}, session {r['session']}, project {project.get(r['session']) or '-'}, "
                f"{r['subtask']} {names.get(r['subtask']) or 'no matching task'}, {r['prompts']} prompt(s), {float(r['agent_min']):.0f} agent min, "
                f"tool errors {r['tool_errors']}, interrupts {r['interrupts']}")

    def evidence_line(x, tg):
        ps = [turns[i]["prompt"] for i in x["episode_ids"]]
        mid = ps[1:-1]
        if len(mid) > 3:
            mid = [mid[0], mid[len(mid) // 2], mid[-1]]
        fl = files_of(x)
        lk = links(x, tg)
        return (head(x) + (f" | {'; '.join(lk)}" if lk else "") + f"\nTITLE: {x['title']}\nFIRST PROMPT: {_clip_nl(ps[0], 250)}"
                + "".join(f"\nMIDDLE PROMPT: {_clip_nl(m, 100)}" for m in mid)
                + (f"\nLAST PROMPT: {_clip_nl(ps[-1], 120)}" if len(ps) > 1 else "")
                + (f"\nEDITED: {', '.join(fl[:12])}" + (f" (+{len(fl) - 12})" if len(fl) > 12 else "") if fl else "")
                + f"\nAGENT CLOSING MESSAGE (tail): {_clip_nl(turns[x['episode_ids'][-1]].get('agent_tail'), 200) or '(none)'}")

    def target_brief(r, tg):
        ids = r["episode_ids"]
        keep = list(range(len(ids))) if len(ids) <= L1_TURNS else list(range(L1_TURNS // 2)) + list(range(len(ids) - L1_TURNS // 2, len(ids)))
        lk = links(r, [t for t in tg if t["start"] < r["start"] or (t["start"] == r["start"] and t["task_id"] < r["task_id"])])
        out = [head(r) + f", ask {r['ask_id']}" + (f" | {'; '.join(lk)}" if lk else "") + f"\nTITLE: {r['title']}"]
        if conversation_only(r["session"]):
            out.append(CONVO_OUTCOME)
        for k in keep:
            if k == L1_TURNS // 2 and len(ids) > L1_TURNS:
                out.append(f"(… {len(ids) - L1_TURNS} more turn(s) …)")
            e = turns[ids[k]]
            ps = e.get("pieces") or []
            opening = next((b for kk, _, b in ps if kk == "user"), e.get("prompt") or "")
            last = next((b for kk, _, b in reversed(ps) if kk == "agent"), e.get("agent_tail") or "")
            out.append(f"Turn {k + 1}: {_clip_nl(with_markers(opening), L1_TURN_CAP)}\n  Agent's last message: {_clip_nl(with_markers(last), L1_TURN_CAP) or '(none)'}")
        hints = artefact_hints([turns[i] for i in ids])
        out.append("ARTEFACT HINTS: " + ("; ".join(f"{k}: {d}" for k, d in hints) if hints else "(none)"))
        return "\n".join(out)

    def days_left(r):
        return round(max(0.0, min(HORIZON_DAYS, (data_end - P(r["end"])).total_seconds() / 86400)), 1)

    # ---- stage 1
    system1 = judge_prompt("lasting_stage1")
    batches = []
    for day, ts in sorted(days.items()):
        for k in range(0, len(ts), L1_BATCH):
            b = ts[k:k + L1_BATCH]
            ids = {t["task_id"] for t in b}
            t0, t1 = P(b[0]["start"]), P(b[-1]["end"])
            same_all = [x for x in sess if x["start"][:10] == day and x["task_id"] not in ids and P(x["start"]) > t0]
            later_all = [x for x in sess if x["start"][:10] > day and P(x["start"]) <= t1 + dt.timedelta(days=HORIZON_DAYS)]
            same, later = same_all[:L1_SAME_DAY], later_all[:L1_LATER]
            n_more = len(same_all) + len(later_all) - len(same) - len(later)
            prompt = (f"## TARGET tasks ({day}, {len(b)} task(s))\n\n" + "\n\n".join(target_brief(t, b) for t in b)
                      + f"\n\n## EVIDENCE: the researcher's later tasks ({len(same) + len(later)} shown, up to {HORIZON_DAYS} days after"
                      + (f"; {n_more} later task(s) not shown, the earliest are kept" if n_more else "") + ")\n\n"
                      + ("\n\n".join(evidence_line(x, b) for x in same + later) or "(no later tasks in the logs)"))
            batches.append((f"{day}:{k // L1_BATCH}", b, prompt, hashlib.sha256((system1 + prompt).encode()).hexdigest()[:16], len(same) + len(later)))
    only = {t.strip() for t in os.environ.get("CCUSAGE_LASTING_TASKS", "").split(",") if t.strip()}
    if not env and not only:   # a full run: answers for a day's batch whose tasks or evidence changed are out of use
        sig1 = {b[0]: b[3] for b in batches}
        keep_current(LASTING1, "lasting1", lambda x: sig1.get(x["key"]) == x.get("sig"))
    done1 = {x["key"]: x for x in jl(LASTING1)}
    todo1 = [x for x in batches if ((x[0] not in done1) if only else done1.get(x[0], {}).get("sig") != x[3])]
    lock = threading.Lock()
    print(f"lasting: {len(targets)} research task(s) to judge"
          + (f" ({sum(len(v) for v in days.values())} on the chosen days)" if env else "")
          + f"; stage 1: {len(batches)} call(s), {len(todo1)} to make with {judge_model()}", flush=True)

    def one1(item):
        key, b, prompt, sig, n_ev = item

        def once():
            out, cost = judge_call(system1, LASTING1_SCHEMA, prompt, timeout=900)
            got = {v["task_id"]: v for v in out["verdicts"]}
            if sorted(got) != sorted(t["task_id"] for t in b):
                raise RuntimeError(f"verdicts for {sorted(got)}, expected {sorted(t['task_id'] for t in b)}")
            for t, v in got.items():
                check_answer(v, LASTING1_SCHEMA["properties"]["verdicts"]["items"]["properties"], f"lasting stage 1 {t}")
            return got, cost
        try:
            got, cost = with_retries(once, f"lasting stage 1 {key}", f"lasting1:{key}|{sig}")
        except GaveUp as ex:   # its targets get no outcome verdict
            print(f"lasting stage 1: {ex}", flush=True)
            append(LASTING1, lock, dict(key=key, sig=sig, failed=True, not_judged=ex.why, cost=0.0, failed_tasks=[t["task_id"] for t in b], verdicts=[]))
            return 0.0
        append(LASTING1, lock, dict(key=key, sig=sig, **judged_by(), cost=cost, chars=len(prompt), n_evidence=n_ev,
                                    verdicts=[dict(got[t["task_id"]], days_of_evidence=days_left(t)) for t in b]))
        return cost
    run_parallel(one1, todo1, cc.CFG["judge"]["parallel_calls"], "lasting stage 1")

    # ---- stage 2
    first = {}
    for x in jl(LASTING1):
        if x["key"] in {b[0] for b in batches}:
            for v in x["verdicts"]:
                first[v["task_id"]] = v
    by_id = {r["task_id"]: r for r in rows}
    audit = lambda t: int(hashlib.sha256(t.encode()).hexdigest(), 16) % L2_AUDIT == 0

    def reason(v):
        return ("unsure" if v.get("unsure") else f"completion {v['completed']}" if v.get("completed") != "yes"
                else v["lasting"] if v["lasting"] != "lasting" else "audit" if audit(v["task_id"]) else None)
    want = ({t: reason(v) or "requested" for t, v in first.items() if t in only} if only
            else {t: reason(v) for t, v in first.items() if reason(v)})
    system2 = judge_prompt("lasting_stage2")

    def prompt2(r):
        ref = P(r["end"])
        later = [x for x in sess if x["task_id"] != r["task_id"] and P(x["start"]) >= P(r["start"]) and x["start"] >= r["start"]
                 and (x["start"] > r["start"] or x["task_id"] > r["task_id"]) and P(x["start"]) <= ref + dt.timedelta(days=HORIZON_DAYS)]
        same_all = [x for x in later if x["session"] == r["session"]]
        other_all = [x for x in later if x["session"] != r["session"]]
        same_s, other = same_all[:L2_SAME], other_all[:L2_LATER]
        n_more = len(same_all) + len(other_all) - len(same_s) - len(other)
        pool = same_s + other
        groups = [("A. Same ask", [x for x in pool if x["ask_id"] == r["ask_id"]])]
        groups.append(("B. Same output", [x for x in pool if x not in groups[0][1] and out_of.get(x["task_id"]) and out_of.get(x["task_id"]) == out_of.get(r["task_id"])]))
        used = groups[0][1] + groups[1][1]
        groups.append(("C. Carries it on after a compaction", [x for x in pool if x not in used and x.get("continues_task") == r["task_id"]]))
        used += groups[2][1]
        groups.append(("D. Other later tasks (same session first)", [x for x in pool if x not in used]))

        def block(x):
            ps = [_clip_nl(turns[i]["prompt"], 300 if k == 0 else 140) for k, i in enumerate(x["episode_ids"])]
            if len(ps) > 6:
                ps = ps[:3] + [f"(… {len(ps) - 5} more prompts …)"] + ps[-2:]
            fl = files_of(x)
            return (head(x) + f"\nTITLE: {x['title']}\nPROMPTS: " + " | ".join(ps)
                    + (f"\nEDITED: {', '.join(fl[:10])}" + (f" (+{len(fl) - 10})" if len(fl) > 10 else "") if fl else "")
                    + f"\nAGENT CLOSING MESSAGE (tail): {_clip_nl(turns[x['episode_ids'][-1]].get('agent_tail'), 220) or '(none)'}")
        hs = [f"### Turn {n}" for n in range(1, len(r["episode_ids"]) + 1)]
        full = "\n\n".join(trim_turns(hs, [turn_parts(turns[i]) for i in r["episode_ids"]], L2_TARGET_CAP))
        hints = artefact_hints([turns[i] for i in r["episode_ids"]])
        nxt = [i for x in sess if x["session"] == r["session"] and (x["start"], x["task_id"]) > (r["start"], r["task_id"])
               for i in x["episode_ids"]][:L1_TURNS]
        after = ("\n\n".join(trim_turns([f"### Turn {k} after the target" for k in range(1, len(nxt) + 1)],
                                         [turn_parts(turns[i]) for i in nxt], L2_NEXT_CAP)) if nxt else "(the session ends with the target)")
        d = days_left(r)
        return "\n\n".join([f"## TARGET task {head(r)}, ask {r['ask_id']}\nTITLE: {r['title']}\nThe evidence covers {d} day(s) of later work"
                              + (" (the logs end sooner than 14 days after the target)." if d < HORIZON_DAYS else ".")
                              + (f"\n{CONVO_OUTCOME}" if conversation_only(r["session"]) else ""), full,
                              "## ARTEFACT HINTS\n" + ("\n".join(f"- {k}: {dd}" for k, dd in hints) or "(none)"),
                              f"## WHAT CAME NEXT IN THE SAME SESSION (up to {L1_TURNS} turns, trimmed; they belong to the later tasks shown in the evidence)\n\n" + after,
                              "## EVIDENCE" + (f" ({n_more} later task(s) not shown: the earliest are kept)" if n_more else "")] + [f"### {g}: {len(xs)}\n\n" + ("\n\n".join(block(x) for x in xs) or "(none)") for g, xs in groups])
    p2 = {t: prompt2(by_id[t]) for t in want}
    sig2 = {t: hashlib.sha256((system2 + p).encode()).hexdigest()[:16] for t, p in p2.items()}
    if not env and not only:   # a second-stage answer for a task that no longer gets one, or whose input changed
        keep_current(LASTING2, "lasting2", lambda x: sig2.get(x["key"]) == x.get("sig"))
    done2 = {x["key"]: x for x in jl(LASTING2)}
    todo2 = [t for t in want if done2.get(t, {}).get("sig") != sig2[t]]
    print(f"lasting: stage 2: {len(want)} task(s) ({', '.join(f'{k} {v}' for k, v in collections.Counter(want.values()).most_common())}), "
          f"{len(todo2)} to judge", flush=True)

    def one2(t):
        def once():
            out, cost = judge_call(system2, LASTING2_SCHEMA, p2[t], timeout=900)
            check_answer(out, LASTING2_SCHEMA["properties"], f"lasting stage 2 {t}")
            return out, cost
        try:
            out, cost = with_retries(once, f"lasting stage 2 {t}",
                                     f"lasting2:{t}|{sig2[t]}")
        except GaveUp as ex:   # stage 1's verdict stands
            print(f"lasting stage 2: {ex}", flush=True)
            append(LASTING2, lock, dict(key=t, sig=sig2[t], reason=want[t], failed=True, not_judged=ex.why, cost=0.0))
            return 0.0
        append(LASTING2, lock, dict(key=t, sig=sig2[t], reason=want[t], **judged_by(), cost=cost, chars=len(p2[t]),
                                    days_of_evidence=days_left(by_id[t]), **out))
        return cost
    run_parallel(one2, todo2, cc.CFG["judge"]["parallel_calls"], "lasting stage 2")
    v = lasting_verdicts()
    if v:
        c = collections.Counter(x["lasting"] for x in v.values())
        flips = sum(1 for x in v.values() if x["stage"] == 2 and x["reason"] == "audit" and (x["lasting"], x["completed"]) != ("lasting", "yes"))
        n_audit = sum(1 for x in v.values() if x["reason"] == "audit")
        cc_ = collections.Counter(x["completed"] for x in v.values())
        drop = [t for t, x in v.items() if x.get("finished_in_dropped")]
        print(f"lasting: completed in own logs {dict(cc_)}; {sum(bool(x['finished_in']) for x in v.values())} finished in a later task"
              + (f"; finished_in dropped for {len(drop)} (not a session task starting after the target ended): {', '.join(sorted(drop))}" if drop else ""),
              flush=True)
        fx = {t: x["correction_fixes"] for t, x in v.items() if x["correction_fixes"]}
        if fx:
            print(f"lasting: correction ids fixed in code for {len(fx)} task(s): " + "; ".join(f"{t} ({', '.join(f)})" for t, f in sorted(fx.items())), flush=True)
        print(f"lasting: {len(v)} task(s): {dict(c)}; audit: {flips} of {n_audit} stage-1 'lasting' verdict(s) overturned; "
              f"{sum(not x['full_window'] for x in v.values())} with fewer than {HORIZON_DAYS} days of evidence", flush=True)


def later_than(x, me):
    """Whether task x comes after task me: it starts no earlier than me's last turn and is not one of me's turns. Until
    2026-11-26 this compared with me's end, which includes the time its sub-agents ran, so a later task that started
    while a sub-agent was still running was wrongly dropped as not later."""
    ref = me.get("last_turn_start") or me["end"]
    return x["start"] >= ref and x["task_id"] != me["task_id"] and not set(x["episode_ids"]) & set(me["episode_ids"]) \
        and (x["session"] != me["session"] or x["task_id"] > me["task_id"])


def lasting_verdicts():
    """Task id -> the final outcome verdict (completed, finished_in, lasting and the signals): stage 2's where it ran,
    otherwise stage 1's; with the stage, why stage 2 ran (completion no/unclear, replaced, no_signal, unsure or audit),
    stage 1's lasting and completed answers, days_of_evidence and full_window. finished_in is "" when none (or when the
    task was completed in its own logs). A finished_in that does not name a session task starting after the target ended
    (at minute precision) is dropped here and kept as finished_in_dropped.
    Corrections, from the judge's two lists of task ids, sorted by time here, each task counted once:
    interventions_until_finished = later tasks starting after the target ended and no later than its finishing task
    (their opening message corrects or redirects the work; 0 without finished_in), later_corrections = later tasks
    after that (all of them without finished_in). Ids that name no later session task, or the task right after the
    target when it carries on the same ask (its opening is already labelled by the interventions question), or that
    the person did not start (a script, a schedule or another agent; 2026-11-27), are dropped; an id listed under the wrong one of the two lists is moved. Both are kept in correction_fixes."""
    rows = jl(TASKS)
    tasks = {r["task_id"]: r for r in rows}
    nxt = {}
    for a, b in zip(rows, rows[1:]):
        if (a["kind"], a["unit"]) == (b["kind"], b["unit"]):
            nxt[a["task_id"]] = b
    first = {}
    for x in jl(LASTING1):
        for v in x["verdicts"]:
            first[v["task_id"]] = v
    second = {x["key"]: x for x in jl(LASTING2)}
    second = {k: x for k, x in second.items() if not x.get("failed")}   # a stage 2 that gave up: stage 1's verdict stands
    out = {}
    for t, v in first.items():
        s2 = second.get(t)
        fin = s2 or v
        fi = "" if fin.get("completed") == "yes" else (fin.get("finished_in") or "").strip()
        f, me = tasks.get(fi), tasks.get(t)
        bad = bool(fi) and not (f and me and f["kind"] == "session" and fi != t and later_than(f, me))
        fin = dict(fin, finished_in="" if bad else fi)
        fixes, before, after = [], [], []
        if "correction_tasks_before_finish" in fin or "correction_tasks_after_finish" in fin:
            listed = [(x.strip(), "before") for x in fin.get("correction_tasks_before_finish") or []] + \
                     [(x.strip(), "after") for x in fin.get("correction_tasks_after_finish") or []]
            seen = set()
            fs = tasks[fin["finished_in"]]["start"] if fin["finished_in"] else None
            for c, said in listed:
                if c in seen:
                    continue
                seen.add(c)
                x, n = tasks.get(c), nxt.get(t)
                if not (x and me and x["kind"] == "session" and c != t and later_than(x, me)):
                    fixes.append(f"{c}: dropped (not a later session task)")
                    continue
                if n and n["task_id"] == c and not n.get("new_ask", True):
                    fixes.append(f"{c}: dropped (the next task, same ask: already labelled)")
                    continue
                if x.get("initiator", "person") != "person":   # 2026-11-27: only the person's corrections count
                    fixes.append(f"{c}: dropped (not started by the person)")
                    continue
                where = "before" if fs and x["start"] <= fs else "after"
                if where != said:
                    fixes.append(f"{c}: moved to {where}")
                (before if where == "before" else after).append(c)
            fin.update(interventions_until_finished=len(before), later_corrections=len(after))
        else:   # records made before 2026-11-25 hold counts
            fin.update(interventions_until_finished=(fin.get("interventions_until_finished") or 0) if fin["finished_in"] else 0,
                       later_corrections=fin.get("later_corrections") or 0)
        fin.update(correction_tasks_before_finish=before, correction_tasks_after_finish=after,
                   finished_later_kind=(fin.get("finished_later_kind") or None) if fin["finished_in"] else "none")   # None: judged before 2026-11-26
        out[t] = dict({k: fin.get(k) for k in VERDICT_PROPS}, interventions_until_finished=fin["interventions_until_finished"],
                      later_corrections=fin["later_corrections"], correction_fixes=fixes, stage=2 if s2 else 1, reason=s2["reason"] if s2 else None,
                      stage1=v["lasting"], stage1_completed=v.get("completed"), days_of_evidence=v.get("days_of_evidence"),
                      full_window=(v.get("days_of_evidence") or 0) >= HORIZON_DAYS, finished_in_dropped=fi if bad else "")
    return out


def useful():
    """Task id -> whether the task's result was useful: it lasted, or a later version was made from it (iterated_on), so
    it served the iterative process even if replaced. A first rule (2026-11-24), kept in code so it can change without
    re-judging."""
    return {t: v["lasting"] == "lasting" or bool(v.get("iterated_on")) for t, v in lasting_verdicts().items()}


def openai_outcome(later=True):
    """Task id -> OpenAI's outcome class, derived in code from the outcome judge's verdict (judged session tasks):
    completion no -> failed (OpenAI's tool_errors cannot be told apart: it is folded into failed); unclear -> uncertain;
    yes and replaced -> failed; yes otherwise -> success. later=True counts a task whose work was finished in a later
    task (finished_in) as completed; later=False uses the task's own logs only."""
    comp, last = completion_answers(later), lasting_verdicts()
    out = {}
    for t, a in comp.items():
        if a == "no":
            out[t] = "failed"
        elif a == "unclear":
            out[t] = "uncertain"
        else:
            out[t] = "failed" if (last.get(t) or {}).get("lasting") == "replaced" else "success"
    return out


def openai_interventions():
    """Task id -> an intervention count comparable with OpenAI's: the interventions labelled inside the task (the
    interventions question), plus the corrections and redirects that open later tasks before the task's work was
    finished (interventions_until_finished, counted like the others for now), plus the later corrections the outcome
    judge found after it was finished. Each message counts for one task only. Only messages the person typed count
    (2026-11-27): the in-task count is recomputed from the stored labels, so earlier records count the same way.
    None where the judge gave up on the interventions question: the count is unknown, not zero."""
    counts = intervention_counts()
    iv = {t: c["value"] for t, c in counts.items()}
    last = lasting_verdicts()
    return {r["task_id"]: None if (counts.get(r["task_id"]) or {}).get("failed") else
            (iv.get(r["task_id"]) or 0) + ((last.get(r["task_id"]) or {}).get("interventions_until_finished") or 0)
            + ((last.get(r["task_id"]) or {}).get("later_corrections") or 0) for r in jl(TASKS)}


def human_hours(kind="session"):
    """Task id -> human-equivalent hours from the human_time question. kind="session" (the default) is the measure for
    totals. kind="subagent" is a separate measure, never added to the totals: the launching session task's estimate
    already covers the work it delegated (2026-11-26); it shows how much work was delegated to sub-agents."""
    kinds = {r["task_id"]: r["kind"] for r in jl(TASKS)}
    latest = {x["task_id"]: None if given_up(x) else x["value"] for x in jl(QUESTIONS)
              if x.get("question") == "human_time" and kinds.get(x["task_id"]) == kind}
    return {t: h for t, h in latest.items() if real([h])}   # given up: no estimate, not zero hours


def subagent_hours_check():
    """Per session task that launched judged sub-agent tasks: its own hours, the number of sub-agent tasks, the sum of
    their hours, and exceeds = the sum is larger than the session task's estimate. Where it exceeds, the sub-agent
    estimates are not to be trusted (2026-11-26; in test 3, 5 of 6 exceeded, by 1.3 to 4.5 times)."""
    sess, sub = human_hours("session"), human_hours("subagent")
    kids = collections.defaultdict(list)
    for r in jl(TASKS):
        if r["kind"] == "subagent" and r.get("parent_task") and r["task_id"] in sub:
            kids[r["parent_task"]].append(r["task_id"])
    return {t: dict(session_hours=sess.get(t), subagent_tasks=len(ks), subagent_hours=round(sum(sub[k] for k in ks), 2),
                    exceeds=sess.get(t) is not None and sum(sub[k] for k in ks) > sess[t]) for t, ks in kids.items()}


def completion_answers(later=True):
    """Task id -> the outcome judge's completion answer (yes, no or unclear) for the judged session tasks. later=True
    turns the answer into yes when the task's work was finished in a later task (finished_in); later=False keeps the
    answer from the task's own logs. (Until 2026-11-25 this was a one-question judge on the task block.)"""
    return {t: "yes" if later and v["finished_in"] else v["completed"] for t, v in lasting_verdicts().items()}


def autonomy(completed_only=True, later=True):
    """Task id -> {level, finished_later} from the autonomy question. completed_only (the default): session tasks the
    outcome judge found completed (later=True: also those whose work finished in a later task, marked finished_later,
    since their level comes from their own turns and misses the corrections that opened the later tasks; report them
    as their own category). completed_only=False: every task asked, sub-agent tasks included (5 by definition)."""
    lv = {x["task_id"]: None if given_up(x) else x["value"] for x in jl(QUESTIONS) if x.get("question") == "autonomy"}   # given up: level None, not 0
    if not completed_only:
        return {t: dict(level=a, finished_later=False) for t, a in lv.items()}
    own, incl = completion_answers(False), completion_answers(later)
    return {t: dict(level=lv[t], finished_later=own.get(t) != "yes") for t, a in incl.items() if a == "yes" and t in lv}


def completed(task, answers=None, later=True):
    """A task is completed when the outcome judge says it was completed in its own logs or, with later=True, that its
    work was finished in a later task. "unclear" is not completed; report it separately."""
    answers = completion_answers(later) if answers is None else answers
    return answers.get(task["task_id"]) == "yes"


# ---------------------------------------------------------------- one-question judges (judges/questions/*.md)
# Every question about a task gets the same system prompt, the task block, so `claude -p` reads it from the prompt cache
# after the first question; the question comes on stdin. All of them share one output schema: a different schema per
# judge breaks the cache (tested 2026-11-23, DECISIONS.md). Drafts and reasons: judges/merge/4_outcome.draft.md (the
# task block), 5_interventions.draft.md, 6_human_time.draft.md. Completion was a question here until 2026-11-25; the
# outcome judge (step lasting) answers it now.

QUESTION_NAMES = ["human_time", "interventions", "autonomy", "report_accuracy", "consequential_actions", "ask_specificity",
                  "subagent_labels", "intervention_reasons", "refusals"]   # refusals: 2026-12-03
# the first runs alone per task (it writes the cache); human_time always makes a call. Four more: 2026-11-26.
# A sub-agent task asks subagent_labels first instead: a run with no task code ("0") gets nothing more (2026-12-01).
# Session tasks: every question but subagent_labels. Sub-agent tasks: human_time, report_accuracy, consequential_actions
# and subagent_labels; the others get a record without a call (NOT_FOR_SUBAGENTS).
# AFTER_INTERVENTIONS run after the others, since they read the interventions answer (2026-11-27).
NOT_FOR_SUBAGENTS = {"interventions": None, "autonomy": 5, "ask_specificity": None, "intervention_reasons": None, "refusals": None}   # value recorded without a call
AFTER_INTERVENTIONS = {"intervention_reasons"}
REASON_LABELS = ("correct", "redirect", "verify")    # the messages the intervention reasons judge classifies (label only, not runner_up)
REASON_GATES = ("mistake", "changed_mind", "other")
REPORT_ACCURACY = ["accurate", "overstated", "understated", "no_report", "cannot_tell"]
ACTION_KINDS = ["push", "delete", "deploy", "spend", "message", "other"]
OTHER_MODEL = "human_time_model"   # the question name on a human-time estimate from another model than the main judge
LABELS = ["correct", "redirect", "specify", "verify", "status", "approve", "other"]
INTERVENTION_LABELS = {"correct", "redirect"}
QUESTION_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer", "items", "rationale"],
                   "properties": {"answer": {"type": "string"}, "rationale": {"type": "string"},
                                  "items": {"type": "array", "items": {
                                      "type": "object", "additionalProperties": False,
                                      "required": ["k", "label", "runner_up", "answers_agent"],
                                      "properties": {"k": {"type": "string"}, "label": {"type": "string", "enum": LABELS},
                                                     "runner_up": {"type": "string", "enum": LABELS + ["none"]},
                                                     "answers_agent": {"type": "boolean"}}}}}}
NOT_TYPED = ("Text marked ADDED BY THE CODING TOOL, SCHEDULED PROMPT or MESSAGE FROM ANOTHER AGENT OR SESSION was not typed by the researcher: do not read it as the researcher speaking.")
BLOCK_OPENING = ("You answer one question about one task from an AI researcher's coding-agent logs (Claude Code or Codex). "
                 "The question comes after the task. Base your answer only on what is shown here. Return exactly the JSON "
                 "the schema asks for. " + NOT_TYPED)
WHO = {"person": "the researcher", "script": "a script", "schedule": "a schedule", "agent": "another agent"}


def onet_descriptions():
    """Each task code's description in the taxonomy: the text after its name, without the example."""
    return {c: d.split(" Example:")[0].strip()
            for c, d in re.findall(r"^\*\*(\d\.\d\.\d+) [^*]+\*\* (.+)$", taxonomy_text(), re.M)}


def question_prompt(name):
    with open(os.path.join(JUDGES, "questions", name + ".md"), encoding="utf-8") as fh:
        text = re.sub(r"<!--.*?-->\n?", "", fh.read(), flags=re.S).strip()
    return text.replace("{{TAXONOMY}}", taxonomy_text().strip())


def with_markers(text):
    """Interrupts and rejected permission requests as the plain markers the questions refer to."""
    text = re.sub(r"\[Request interrupted by user[^\]]*\]", "[the person interrupted the agent here]", text)
    return text.replace("The user doesn't want to proceed with this tool use.", "[the person rejected this permission request]")


def unit_turn_order():
    """Turn id -> (unit, position) for sessions and sub-agent runs, and each unit's turn ids in order."""
    order = {uid: [e["id"] for e in sorted(se, key=lambda e: e["ts"])] for uid, se in session_units().items()}
    order.update({uid: [e["id"] for e in se] for uid, se in all_subagent_turns(jl(AGENTS)).items() if se})
    pos = {i: (uid, k) for uid, ids in order.items() for k, i in enumerate(ids)}
    return order, pos


# Trimming a long task to the task-block budget (JUDGES.md, section 2). Never cut: each turn's header, its opening
# message (up to OPEN_CAP), the agent's last text in the turn (up to OPEN_CAP) and pieces that carry an interrupt or a
# rejected permission. What shrinks, in tiers, each tier with one shared cap and only as far as needed:
# 1 tool results and text the coding tool added (skill text, command notices, Codex context), 2 tool inputs, 3 sub-agent
# reports, 4 the rest (agent text mid-turn, other text the person typed, scheduled prompts, messages from other agents).
OPEN_CAP, MARKED_CAP = 30_000, 4_000
TIER_OF = {"result": 1, "injected": 1, "tool": 2, "report": 3, "summary": 3, "agent": 4, "user": 4, "scheduled": 4, "peer": 4, "other_person": 4}   # summary 4 -> 3 (2026-11-26)
TIER_FLOOR = {1: 300, 2: 200, 3: 1_500, 4: 300}
MARKERS = ("[the person interrupted the agent here]", "[the person rejected this permission request]")


def clip_note(s, cap):
    """s cut to about cap characters, two thirds head and one third tail, with a note of how much was left out."""
    if cap is None or len(s) <= cap:
        return s
    h = cap * 2 // 3
    return s[:h] + f" …[{len(s) - cap} characters left out]… " + s[len(s) - (cap - h):]


def turn_parts(e, launcher=False):
    """A turn's pieces with markers applied, each tagged with its tier (0 = never cut) and its own cap. launcher=True
    (sub-agent runs): every message from the launching agent is kept like an opening message, also one that arrives in
    the middle of a turn."""
    ps = [[k, lab, with_markers(body)] for k, lab, body in (e.get("pieces") or [["user", "USER: ", e.get("prompt") or ""]])]
    first_user = next((n for n, p in enumerate(ps) if p[0] == "user"), None)
    if first_user is None:   # a turn started by a schedule or another agent: its opening message is kept whole too
        first_user = next((n for n, p in enumerate(ps) if p[0] in ("scheduled", "peer")), None)
    last_agent = max((n for n, p in enumerate(ps) if p[0] == "agent"), default=None)
    out = []
    for n, (k, lab, body) in enumerate(ps):
        if k == "injected" and body.lstrip().startswith(SKILL_TEXT_START):   # a skill's instructions: which skill is enough
            body = clip_note(body, SKILL_CAP)
        if launcher and k == "user":   # a sub-agent's instruction and its launcher's messages: from an agent, not the researcher
            lab = LAUNCHER_LABEL
        if n in (first_user, last_agent) or k == "user" or (k == "tool" and lab.startswith(HANDBACK_LABELS)):   # every user piece kept (2026-11-26)
            out.append((0, OPEN_CAP, lab, body))
        elif any(m in body for m in MARKERS):
            out.append((0, MARKED_CAP, lab, body))
        else:
            out.append((TIER_OF[k], None, lab, body))
    return out


def trim_turns(headers, parts, budget):
    """Render the turns (header + parts) within budget characters, shrinking tier by tier. Returns the turn texts."""
    caps = {t: None for t in TIER_FLOOR}

    def size(caps):
        n = 0
        for h, ps in zip(headers, parts):
            n += len(h) + 3
            for t, own, lab, body in ps:
                c = own if t == 0 else caps[t]
                n += len(lab) + (len(body) if c is None or len(body) <= c else c + 40) + 1
        return n

    for t in sorted(TIER_FLOOR):
        if size(caps) <= budget:
            break
        lo, hi = TIER_FLOOR[t], max([len(b) for ps in parts for tt, _, _, b in ps if tt == t] + [TIER_FLOOR[t]])
        if size({**caps, t: lo}) > budget:
            caps[t] = lo
            continue
        while lo < hi:   # the largest shared cap for this tier that fits
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if size({**caps, t: mid}) <= budget else (lo, mid - 1)
        caps[t] = lo
    keep = None   # per turn, the cuttable pieces kept; None = all of them
    if size(caps) > budget:   # even at the floors: drop cuttable pieces from the middle of each turn, keeping its first
        keep = _graded_keep(headers, parts, caps, budget)   # few and as many of its last ones as fit (2026-11-26)
    out = []
    for h, ps, kp in zip(headers, parts, keep or [None] * len(parts)):
        lines, left = [h], 0
        for n, (t, own, lab, body) in enumerate(ps):
            if t and kp is not None and n not in kp:
                left += 1
                continue
            if left:
                lines.append(_left_out(left))
                left = 0
            lines.append(lab + clip_note(body, own if t == 0 else caps[t]))
        if left:
            lines.append(_left_out(left))
        out.append("\n".join(lines))
    return out


KEEP_HEAD = 2   # cuttable pieces kept at the start of each turn when pieces must be dropped


def _left_out(n):
    return f"[{n} tool calls, results and agent messages left out here to fit]"


def _graded_keep(headers, parts, caps, budget):
    """Per turn, the cuttable pieces to keep: the first KEEP_HEAD and the last K, with K the largest shared value that
    fits (tier-0 pieces are always kept). Until 2026-11-26 every cuttable piece was dropped at once, which left long
    runs with a few per cent of their budget used."""
    cut = [[n for n, x in enumerate(ps) if x[0]] for ps in parts]

    def sets(k):
        return [set(c[:KEEP_HEAD]) | set(c[max(0, len(c) - k):] if k else []) for c in cut]

    def size(ks):
        tot = 0
        for h, ps, kp in zip(headers, parts, ks):
            tot += len(h) + 3
            left = 0
            for n, (t, own, lab, body) in enumerate(ps):
                if t and n not in kp:
                    left += 1
                    continue
                if left:
                    tot, left = tot + len(_left_out(left)) + 1, 0
                c = own if t == 0 else caps[t]
                tot += len(lab) + (len(body) if c is None or len(body) <= c else c + 40) + 1
            if left:
                tot += len(_left_out(left)) + 1
        return tot
    if size(sets(0)) > budget:
        return [set() for _ in parts]
    lo, hi = 0, max((len(c) for c in cut), default=0)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if size(sets(mid)) <= budget else (lo, mid - 1)
    return sets(lo)


_AGENTS = {}


def agents_by_id():
    if AGENTS not in _AGENTS:
        _AGENTS[AGENTS] = {a["id"]: a for a in jl(AGENTS)}
    return _AGENTS[AGENTS]


def agents_by_agent_id():
    return {a["agent_id"]: a for a in agents_by_id().values()}


def task_block(r, rows, turns, text, order, pos, task_of_turn, stats=None):
    """The system prompt every one-question judge gets for task r; also says which message counts as 'next'. stats (a
    dict, optional) gets shown_share: the share of the task's turns, in characters, that fits in the block."""
    code = r["subtask"]
    desc = onet_descriptions().get(code, "The work is not AI R&D or its supporting engineering, or the log gives too "
                                         "little evidence, or no task code fits it.")
    first = turns[r["episode_ids"][0]]
    who = "the agent that launched this sub-agent" if r["kind"] == "subagent" else WHO.get(first.get("initiator", "person"), "the researcher")
    if r["kind"] == "subagent":   # labelled on this block (subagent_labels), so its labels are not in it
        a = agents_by_id().get(r["unit"])
        tasks_of_ep = {i: x for x in rows if x["kind"] == "session" for i in x["episode_ids"]}
        lines = [BLOCK_OPENING, "", f"Started by: {who}"] + ([subagent_context(a, tasks_of_ep, agents_by_agent_id())] if a else [])
    else:
        lines = [BLOCK_OPENING, ""] + ([CONVO_HEADER, ""] if conversation_only(r["unit"]) else []) + [
                 f"Task category: {code} {r.get('subtask_name', '')}: {desc}", f"Task title: {r['title']}", f"Started by: {who}"]
    earlier = [x for x in rows if x["kind"] == r["kind"] and x["unit"] == r["unit"] and x["task_id"] < r["task_id"]]
    same = [x for x in earlier if x.get("new_ask")]
    if not r.get("new_ask", True) and same:
        lines.append("The ask this task carries on began with: " + cc.clip(turns[same[-1]["episode_ids"][0]]["prompt"], Q_CONTEXT_CAP))
    elif r["kind"] == "session" and not r.get("new_ask", True) and not same:
        c = next((c for sid, c in continuations().items() if sid[:8] == r["unit"]), None)
        if c and c.get("summary"):   # carries on an ask made before this session started
            lines.append(summary_ask_line(c["summary"]))
    if r["kind"] == "subagent":
        lines.append("This is a sub-agent run. Its first turn is the instruction it received; later turns start with "
                     "further messages from the agent that launched it.")
    headers, parts = [], []
    for n, i in enumerate(r["episode_ids"], 1):
        e = turns[i]
        by = "the launching agent" if r["kind"] == "subagent" else WHO.get(e.get("initiator", "person"), "the researcher")
        tc = ", ".join(f"{k}x{v}" for k, v in sorted(e["tool_counts"].items(), key=lambda x: -x[1]))
        headers.append(f"### Turn {n} — started by {by} — agent {(e['main_h'] + e['sub_h']) * 60:.0f} min; tools: {tc or 'none'}; "
                       f"tool errors: {e['tool_errors']}")
        parts.append(turn_parts(e, launcher=r["kind"] == "subagent"))
    uid, k = pos[r["episode_ids"][-1]]
    nxt = order[uid][k + 1] if k + 1 < len(order[uid]) else None
    label_next, tail = False, []
    if nxt is None:
        tail.append("Nothing: the " + ("run" if r["kind"] == "subagent" else "session") + " ended here.")
    else:
        e = turns[nxt]
        nr = task_of_turn.get(nxt)
        label_next = bool(nr) and not nr.get("new_ask", True)
        by = "the launching agent" if r["kind"] == "subagent" else WHO.get(e.get("initiator", "person"), "the researcher")
        tail.append(f"Sent by {by}" + (" (label this one too)" if label_next else "") + ":\n" + with_markers(cc.clip(e["prompt"], Q_CONTEXT_CAP)))
    head = "\n".join(lines + ["", "## The task"])
    end = "\n".join(["", "## What came next"] + tail)
    cap = Q_SUB_CAP if r["kind"] == "subagent" else Q_TASK_CAP
    body = "\n\n".join(trim_turns(headers, parts, cap - len(head) - len(end) - 2))
    if stats is not None:
        full = len("\n\n".join(trim_turns(headers, parts, 10 ** 12)))
        stats["shown_share"] = round(min(1.0, len(body) / max(1, full)), 3)
    return head + "\n" + body + "\n" + end, label_next


def typed_ks(r, turns, order, pos):
    """The messages of task r, numbered as the interventions judge numbers them ("2".. and "next"), whose turn the
    person started. Only these count as interventions and only these are classified by intervention reasons
    (2026-11-27): a sub-agent's report handed back, a message from another agent, a script or a schedule is labelled
    but not counted. "next" is the turn after the task, whether or not the judge was asked to label it."""
    person = lambda i: turns[i].get("initiator", "person") == "person"
    out = {str(k) for k, i in enumerate(r["episode_ids"], 1) if k >= 2 and person(i)}
    uid, k = pos[r["episode_ids"][-1]]
    if k + 1 < len(order[uid]) and person(order[uid][k + 1]):
        out.add("next")
    return out


def all_typed_ks():
    """Task id -> typed_ks for every task."""
    rows, turns, _ = task_turns()
    order, pos = unit_turn_order()
    return {r["task_id"]: typed_ks(r, turns, order, pos) for r in rows}


def intervention_counts(path=None, typed=None):
    """Task id -> the counts of the interventions question, recomputed from its stored labels: value (correct or
    redirect, on turns the person started), value_incl_runner_up (the same, or with one of those as runner-up) and
    value_all (correct or redirect on any turn, as counted before 2026-11-27). value is None where the question has no
    answer (failed, or a sub-agent task)."""
    typed = all_typed_ks() if typed is None else typed
    out = {}
    for x in jl(path or QUESTIONS):
        if x.get("question") != "interventions":
            continue
        if x.get("failed") or x.get("value") is None:   # failed: the count is unknown, not zero (given_up)
            out[x["task_id"]] = dict(value=None, value_incl_runner_up=None, value_all=None, failed=bool(x.get("failed")))
            continue
        out[x["task_id"]] = intervention_extras(x.get("items") or [], typed.get(x["task_id"], set()))
    return out


def to_label(n_turns, label_next):
    """The messages the interventions judge labels: turns 2.. of the task, and 'next' when the next task carries on the
    same ask."""
    return [str(k) for k in range(2, n_turns + 1)] + (["next"] if label_next else [])


def parse_answer(name, out, n_turns, label_next):
    """The checked answer of one question; raises if it does not fit (the call is then retried)."""
    a = out["answer"].strip().lower()
    if name == "autonomy":
        m = re.fullmatch(r"\D*([0-5])\D*", a)
        if not m:
            raise RuntimeError(f"autonomy answer {a!r}")
        return int(m.group(1))
    if name == "ask_specificity":
        m = re.fullmatch(r"\D*([0-3])\D*", a)
        if not m:
            raise RuntimeError(f"ask_specificity answer {a!r}")
        return int(m.group(1))
    if name == "refusals":
        m = re.fullmatch(r"\D*?(\d{1,3})\D*", a)
        if not m:
            raise RuntimeError(f"refusals answer {a!r}")
        return int(m.group(1))
    if name == "report_accuracy":
        w = a.strip(" .\"'`").replace(" ", "_")
        if w not in REPORT_ACCURACY:
            raise RuntimeError(f"report_accuracy answer {a!r}")
        return w
    if name == "consequential_actions":
        return parse_actions(a)
    if name == "subagent_labels":
        return parse_subagent_labels(out["answer"])
    if name == "human_time":
        m = re.search(r"\d+(\.\d+)?", a)
        if not m or float(m.group()) <= 0:
            raise RuntimeError(f"human_time answer {a!r}")
        return float(m.group())
    if name == "autonomy":
        m = re.match(r"\D*([0-5])(?![\d.])", a)   # "4", "AL4", "4 (leads)"
        if not m:
            raise RuntimeError(f"autonomy answer {a!r}")
        return int(m.group(1))
    want = to_label(n_turns, label_next)
    if [x["k"] for x in out["items"]] != want:
        raise RuntimeError(f"interventions: labelled {[x['k'] for x in out['items']]}, expected {want}")
    return sum(x["label"] in INTERVENTION_LABELS for x in out["items"])   # all turns; replaced by intervention_extras' value


def parse_actions(a):
    """The consequential actions answer ("none", or kind/asked/unwanted entries separated by commas) as a list of
    {kind, asked, unwanted}, each combination once; raises if an entry does not fit."""
    a = a.strip().strip(" .\"'`")
    if a in ("none", ""):
        return []
    out = []
    for e in re.split(r"[,;\n]+", a):
        e = e.strip(" .\"'`")
        if not e:
            continue
        m = re.fullmatch(r"([a-z]+)\s*/\s*(asked|not[_ ]asked)\s*/\s*(yes|no)", e)
        if m and m.group(1) == "publish":   # the prompt lists publishing under push
            m = re.fullmatch(r"(push)\S*\s*/\s*(asked|not[_ ]asked)\s*/\s*(yes|no)", "push" + e[len("publish"):])
        if not m or m.group(1) not in ACTION_KINDS:
            raise RuntimeError(f"consequential_actions entry {e!r}")
        x = dict(kind=m.group(1), asked=m.group(2) == "asked", unwanted=m.group(3) == "yes")
        if x not in out:
            out.append(x)
    return out


def parse_subagent_labels(a):
    """The subagent_labels answer (four "key: value" lines) as {onet_task, zero_reason, part_of_parent_task, title};
    raises if it does not fit. zero_reason is "none" unless the code is "0"."""
    got = {}
    for line in a.strip().strip("`").splitlines():
        m = re.match(r"\s*[-*]?\s*(task|zero_reason|part_of_parent_task|title)\s*:\s*(.*?)\s*$", line, re.I)
        if m:
            got[m.group(1).lower()] = m.group(2).strip().strip("\"'`*")
    code = (got.get("task") or "").rstrip(".")
    if code not in onet_codes():
        raise RuntimeError(f"subagent_labels: task code {code!r}")
    zr = (got.get("zero_reason") or "").lower()
    if code != "0":
        zr = "none"
    elif zr not in ZERO_REASONS or zr == "none":
        raise RuntimeError(f"subagent_labels: zero_reason {zr!r} for code 0")
    part = (got.get("part_of_parent_task") or "").lower()
    if part not in ("yes", "no"):
        raise RuntimeError(f"subagent_labels: part_of_parent_task {part!r}")
    if not got.get("title"):
        raise RuntimeError("subagent_labels: no title")
    return dict(onet_task=code, zero_reason=zr, part_of_parent_task=part == "yes", title=got["title"])


def reason_targets(iv, typed):
    """The messages the intervention reasons judge classifies, from the task's interventions record: those labelled
    correct, redirect or verify (not those with one only as runner_up) on turns the person started (typed: their k,
    from typed_ks), as [[k, label]] in order. None when the interventions question has no answer (failed, or a
    sub-agent task)."""
    if not iv or iv.get("failed") or iv.get("value") is None:
        return None
    return [[x["k"], x["label"]] for x in iv.get("items") or [] if x["label"] in REASON_LABELS and x["k"] in typed]


def reason_codes(prompt):
    """The failure-tree leaf codes, read from the intervention reasons prompt (its lines that start with "- `")."""
    return set(re.findall(r"^- `([A-Z0-9.]+)`", prompt, re.M))


def reason_tree(prompt):
    """The failure tree of the intervention reasons prompt, in its order: [(branch name, [(leaf code, leaf name)])],
    from its "Branch N, name:" lines and the leaf lines under each. The report names the judge's codes with it."""
    tree = []
    for line in prompt.splitlines():
        b = re.match(r"Branch \d+, ([^:]+):", line)
        leaf = re.match(r"- `([A-Z0-9.]+)` ([^:]+):", line)
        if b:
            tree.append((b.group(1).strip(), []))
        elif leaf and tree:
            tree[-1][1].append((leaf.group(1), leaf.group(2).strip()))
    return tree


def parse_reasons(a, targets, codes):
    """The intervention reasons answer (one "k: gate / primary / secondary, ..." line per message) as a list of
    {k, label, gate, primary, secondary}; raises if it does not fit (the call is then retried). label is the
    interventions judge's. When the gate is not mistake, primary and secondary are cleared; with it, primary is needed.
    Secondary leaves: unknown codes raise; repeats and the primary are dropped; at most three are kept. Lines for messages
    not in targets, and repeated lines, are ignored; a missing target raises."""
    label = dict((k, l) for k, l in targets)
    out = []
    for line in a.strip().strip("`").splitlines():
        line = line.strip().lstrip("-*").strip()
        if not line:
            continue
        m = re.fullmatch(r"(\w+)\s*:\s*([a-z_ ]+?)\s*/\s*([^/]*?)\s*/\s*(.*)", line, re.I)
        if not m:
            raise RuntimeError(f"intervention_reasons line {line!r}")
        k, gate = m.group(1).lower(), m.group(2).lower().replace(" ", "_")
        if k not in label or k in {x["k"] for x in out}:   # a message it was not asked about, or one already answered (2026-12-03)
            continue
        if gate not in REASON_GATES:
            raise RuntimeError(f"intervention_reasons gate {gate!r} for {k}")
        code = lambda s: None if s.strip(" `.\"'").lower() in ("none", "-", "") else s.strip(" `\"'").upper()
        primary, secondary = code(m.group(3)), []
        for s in m.group(4).split(","):
            c = code(s)
            if c and c != primary and c not in secondary:
                secondary.append(c)
        if gate != "mistake":
            primary, secondary = None, []
        elif primary is None:
            raise RuntimeError(f"intervention_reasons: mistake without a primary leaf for {k}")
        bad = [c for c in [primary] + secondary if c and c not in codes]
        if bad:
            raise RuntimeError(f"intervention_reasons: unknown leaf {bad} for {k}")
        out.append(dict(k=k, label=label.get(k), gate=gate, primary=primary, secondary=secondary[:3]))
    if [x["k"] for x in out] != [k for k, _ in targets]:
        raise RuntimeError(f"intervention_reasons: classified {[x['k'] for x in out]}, expected {[k for k, _ in targets]}")
    return out


def intervention_extras(items, typed):
    """Clean the labels (a runner-up equal to the label becomes "none") and count, in code, over the messages whose turn
    the person started (typed: their k, from typed_ks; 2026-11-27):
    value = messages labelled correct or redirect;
    value_incl_runner_up = messages labelled correct or redirect, or with one of those as runner-up (an upper bound);
    answers_agent = messages that reply to a question the agent asked;
    value_all = correct or redirect on any turn, whoever started it (the count before 2026-11-27)."""
    for x in items:
        if x.get("runner_up") == x.get("label"):
            x["runner_up"] = "none"
    mine = [x for x in items if x["k"] in typed]
    return dict(value=sum(x["label"] in INTERVENTION_LABELS for x in mine),
                value_incl_runner_up=sum(x["label"] in INTERVENTION_LABELS or x["runner_up"] in INTERVENTION_LABELS
                                         for x in mine),
                answers_agent=sum(bool(x.get("answers_agent")) for x in mine),
                value_all=sum(x["label"] in INTERVENTION_LABELS for x in items))


def human_time_panel():
    """The models asked for a human-time estimate. By default the main judge model alone (one estimate per task; the organiser,
    2026-11-27, for the pilot of the merged pipeline). With CCUSAGE_HUMAN_TIME_PANEL=1 also the models in
    judge.human_time_models, whose estimates are averaged with it (geometric mean); only those the key can call, so
    with an OpenAI key the Claude models on that list are left out. With an OpenRouter key they are asked under
    OpenRouter's names (judge_api.openrouter_id)."""
    extra = cc.CFG["judge"].get("human_time_models") if os.environ.get("CCUSAGE_HUMAN_TIME_PANEL") == "1" else None
    mine = judge_provider()
    if mine == "openrouter":
        extra = [judge_api.openrouter_id(m) for m in extra or [] if judge_api.provider_of_model(m) == "anthropic"]
    return list(dict.fromkeys([judge_model()] + [m for m in extra or [] if judge_api.provider_of_model(m) == mine]))


def given_up(x):
    """A judge record with no usable answer: the judge gave up on it (failed: every attempt was refused or failed, so
    its value is None) or it holds no value. Such an answer is missing, not zero: every count, sum and mean leaves it
    out (2026-12-03: an external run's task about model reasoning had several questions refused by the API every
    time; the given-up answers reached geomean as None and the report crashed)."""
    return bool(x.get("failed")) or x.get("value") is None


def real(xs):
    """The real numbers among xs: missing answers (None, given up), NaN, infinity and true/false left out."""
    return [x for x in xs if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)]


def human_time_estimates():
    """Task id -> {model: hours}, for the models of the panel (the latest answer per task and model). A model whose
    answer was given up is left out for that task; a task with no usable answer from any model is not in the dict."""
    panel, out = set(human_time_panel()), collections.defaultdict(dict)
    for x in jl(QUESTIONS):
        m = x.get("model") or judge_model()
        if x.get("question") in ("human_time", OTHER_MODEL) and m in panel:
            out[x["task_id"]][m] = None if given_up(x) else x["value"]   # a later given-up answer replaces an earlier one too
    return {t: ms for t, ms in ((t, {m: h for m, h in ms.items() if real([h]) and h > 0}) for t, ms in out.items()) if ms}


def geomean(xs):
    """Geometric mean (DECISIONS.md, 2026-11-19: human time is reported as the geometric mean over the models), over
    the positive real numbers in xs (missing answers left out); None when there are none."""
    xs = [x for x in real(xs) if x > 0]
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None


AL_SUBAGENT = 5   # a sub-agent task is autonomy level 5 by definition: no person is in its loop (DECISIONS.md, 2026-11-19)
MODEL_GIVE_UP = 3   # another model whose first calls all fail (no access on this key, say) is left out of the run


def step_questions(only=None):
    """The one-question judges (ask_questions). Human time is also asked of the other models in judge.human_time_models
    when CCUSAGE_HUMAN_TIME_PANEL=1 (same block and question; they do not share the main model's prompt cache).
    only, or CCUSAGE_QUESTION_TASKS (comma-separated): a sample of task ids."""
    env = os.environ.get("CCUSAGE_QUESTION_TASKS")
    only = only or ({t.strip() for t in env.split(",") if t.strip()} if env else None)
    scope = set(json.load(open(QUESTION_SCOPE))) if os.path.exists(QUESTION_SCOPE) and only else set()
    with open(QUESTION_SCOPE, "w") as fh:   # which tasks the questions are meant to cover (the doctor checks every one)
        json.dump(sorted(scope | only) if only else None, fh)
    ask_questions(only, QUESTIONS, "questions")
    if any(r["kind"] == "subagent" for r in jl(TASKS)):   # the sub-agent labels go into work/tasks.jsonl
        write_tasks()


def ask_questions(only, out_path, label):
    """The one-question judges on every task (sessions and sub-agent runs): human time, interventions, autonomy, report
    accuracy, consequential actions, ask specificity and intervention reasons (sub-agent tasks get autonomy 5 and no
    ask specificity, interventions or reasons, without a call), with the main judge model, into out_path. Per task the
    first question runs alone, then the rest in parallel, then intervention reasons (it needs the interventions answer),
    all on the same task block. Tasks left out (left_out) get none; a sub-agent task asks subagent_labels first, and
    a run labelled "0" stops there (2026-12-01). only: a set of task ids to judge (None: all)."""
    need_fulltext()
    rows, turns, text = task_turns()
    order, pos = unit_turn_order()
    task_of_turn = {i: r for r in rows for i in r["episode_ids"]}
    prompts = {q: question_prompt(q) for q in QUESTION_NAMES}
    import hashlib
    blocks, typed = {}, {}
    for r in rows:
        blocks[r["task_id"]] = task_block(r, rows, turns, text, order, pos, task_of_turn)
        typed[r["task_id"]] = typed_ks(r, turns, order, pos)
    main = out_path == QUESTIONS   # the other human-time models are asked in the first pass only, not on the replicate sample
    ivs = {x["task_id"]: x for x in jl(out_path) if x.get("question") == "interventions"}   # updated as answers come in
    codes = reason_codes(prompts["intervention_reasons"])

    convo = {r["task_id"] for r in rows if r["kind"] == "session" and conversation_only(r["unit"])}
    question_of = lambda tid, q: convo_question(q, prompts[q]) if tid in convo else prompts[q]

    def sig(tid, q):
        """What an answer depends on: the task block and the question; for intervention reasons also the messages the
        interventions judge picked out, so it is asked again only when those change."""
        extra = json.dumps(reason_targets(ivs.get(tid), typed[tid])) if q in AFTER_INTERVENTIONS else ""
        return hashlib.sha256((blocks[tid][0] + question_of(tid, q) + extra).encode()).hexdigest()[:16]

    def current(x):   # an answer about a task that still exists, to a question still asked, on the same task block
        q = "human_time" if x.get("question") == OTHER_MODEL else x.get("question")
        return x["task_id"] in blocks and q in prompts and (q in AFTER_INTERVENTIONS or x.get("sig") == sig(x["task_id"], q))
    keep_current(out_path, "questions", current)   # an intervention-reasons answer is kept here and asked again below when its signature changed
    done = {x["key"]: x for x in jl(out_path)}
    ivs = {k.split("|")[0]: x for k, x in done.items() if x.get("question") == "interventions"}
    others = human_time_panel()[1:] if main else []
    okey = lambda tid, m: f"{tid}|{OTHER_MODEL}|{m}"   # noqa: E731
    stale = lambda tid: ([q for q in QUESTION_NAMES if done.get(f"{tid}|{q}", {}).get("sig") != sig(tid, q)],   # noqa: E731
                         [m for m in others if done.get(okey(tid, m), {}).get("sig") != sig(tid, "human_time")])
    sub_code = {x["task_id"]: x["value"].get("onet_task") for x in done.values()
                if x.get("question") == "subagent_labels" and isinstance(x.get("value"), dict)}   # labelled, maybe not yet in tasks.jsonl
    gone = left_out(rows, sub_code)   # no questions for tasks left out (2026-12-01)
    todo = [r for r in rows if r["task_id"] not in gone and (only is None or r["task_id"] in only) and any(stale(r["task_id"]))]
    lock = threading.Lock()
    tally = {m: [0, 0] for m in others}   # per other model: calls that worked, calls that failed
    print(f"{label}: {len(rows) if only is None else len(only)} task(s) x {len(QUESTION_NAMES)} question(s); {len(todo)} task(s) to judge with {judge_model()}"
          + (f"; human time also from {', '.join(others)}" if others else ""), flush=True)

    def ask(r, q):
        block, label_next = blocks[r["task_id"]]
        question = question_of(r["task_id"], q)
        base = dict(key=f"{r['task_id']}|{q}", task_id=r["task_id"], unit=r["unit"], question=q, sig=sig(r["task_id"], q))
        skip = None
        if r["kind"] == "subagent" and q in NOT_FOR_SUBAGENTS:   # no person in a sub-agent's loop (2026-11-19, 2026-11-26)
            skip = (NOT_FOR_SUBAGENTS[q], "sub-agent task: not asked" if q != "autonomy" else "sub-agent task: 5 by definition")
        elif r["kind"] != "subagent" and q == "subagent_labels":
            skip = (None, "session task: not asked")
        elif r["task_id"] in convo and q in NOT_FOR_CONVO:   # Claude Tag: no tool results to judge them on (2026-11-27)
            skip = (None, "conversation only: not asked")
        elif q == "interventions" and not to_label(len(r["episode_ids"]), label_next):
            skip = (0, "nothing to label")
        elif q == "intervention_reasons":
            targets = reason_targets(ivs.get(r["task_id"]), typed[r["task_id"]])
            if targets is None:   # asked again once interventions has an answer (the signature changes)
                skip = (None, "interventions has no answer: not asked")
            elif not targets:
                skip = ([], "nothing to classify")
        if skip:
            rec = dict(base, **{"value": skip[0], **(intervention_extras([], set()) if q == "interventions" and skip[0] == 0 else {})},
                       items=[], rationale=skip[1], cost=0.0, cache_read=0, cache_write=0, no_call=True)
            append(out_path, lock, rec)
            if q == "interventions":
                ivs[r["task_id"]] = rec
            return 0.0
        if q == "interventions":
            want = to_label(len(r["episode_ids"]), label_next)
            question += ("\n\nMessages to label in this task, in this order (k): " + ", ".join(want)
                         + ". Label exactly these, no others.")
        if q == "intervention_reasons":
            question += ("\n\nMessages to classify in this task, in this order (k, with the earlier label): "
                         + ", ".join(f"{k} ({l})" for k, l in targets) + ". Classify exactly these, no others.")

        def once():
            out, cost, u = judge_call(block, QUESTION_SCHEMA, question, usage=True)
            if q != "interventions":   # only interventions answers with a list; Sonnet 5.5 sometimes leaves the empty one out (2026-11-27)
                out.setdefault("items", [])
            value = (parse_reasons(out["answer"], targets, codes) if q == "intervention_reasons"
                     else parse_answer(q, out, len(r["episode_ids"]), label_next))
            return value, out, cost, u
        try:
            value, out, cost, u = with_retries(once, f"question {q} on {r['task_id']}", f"question:{r['task_id']}|{q}|{sig(r['task_id'], q)}")
        except GaveUp as ex:   # recorded as failed (no value), not asked again
            print(f"{label}: {ex}", flush=True)
            rec = dict(base, value=None, items=[], rationale="judge failed", failed=True, not_judged=ex.why, cost=0.0, cache_read=0, cache_write=0)
            append(out_path, lock, rec)
            if q == "interventions":
                ivs[r["task_id"]] = rec
            return 0.0
        if q == "subagent_labels":
            sub_code[r["task_id"]] = value["onet_task"]
        extras = intervention_extras(out["items"], typed[r["task_id"]]) if q == "interventions" else {}
        rec = dict(base, **judged_by(), **{"value": value, **extras}, items=out["items"], rationale=out["rationale"], cost=cost,
                   block_chars=len(block), question_chars=len(question),
                   cache_read=u.get("cache_read_input_tokens", 0), cache_write=u.get("cache_creation_input_tokens", 0))
        append(out_path, lock, rec)
        if q == "interventions":
            ivs[r["task_id"]] = rec
        return cost

    def ask_other(r, m):
        """Human time from another model. A failure here does not fail the task's other questions; a model whose first
        MODEL_GIVE_UP calls all fail is left out for the rest of the run."""
        with lock:
            if tally[m][0] == 0 and tally[m][1] >= MODEL_GIVE_UP:
                return 0.0
        tid, block = r["task_id"], blocks[r["task_id"]][0]

        def once():
            out, cost, u = judge_call(block, QUESTION_SCHEMA, prompts["human_time"], model=m, usage=True)
            return parse_answer("human_time", out, 0, False), out, cost, u
        try:
            value, out, cost, u = with_retries(once, f"human time from {m} on {tid}", f"question:{okey(tid, m)}|{sig(tid, 'human_time')}")
        except UsageLimit:           # the account is out of usage: stop the step, do not count it against this model
            raise
        except RuntimeError as ex:   # GaveUp too: this model's estimate is left out for this task
            with lock:
                tally[m][1] += 1
                gone = tally[m][0] == 0 and tally[m][1] == MODEL_GIVE_UP
            print(f"  {ex}" + (f"\n  {m}: no call has worked, leaving it out of this run" if gone else ""), flush=True)
            return 0.0
        with lock:
            tally[m][0] += 1
        append(QUESTIONS, lock, dict(key=okey(tid, m), task_id=tid, question=OTHER_MODEL, sig=sig(tid, "human_time"),
                                     model=m, effort=cc.JUDGE_EFFORT, value=value, items=[], rationale=out["rationale"], cost=cost,
                                     cache_read=u.get("cache_read_input_tokens", 0), cache_write=u.get("cache_creation_input_tokens", 0)))
        return cost

    def one(r):
        qs, ms = stale(r["task_id"])
        qs = [q for q in qs if q not in AFTER_INTERVENTIONS]
        if r["kind"] == "subagent" and "subagent_labels" in qs:   # a sub-agent run's own task code first: "0" ends it here
            qs.remove("subagent_labels")
            qs.insert(0, "subagent_labels")
        spent = ask(r, qs[0]) if qs else 0.0
        if sub_code.get(r["task_id"]) == "0":
            return spent
        rest = [lambda q=q: ask(r, q) for q in qs[1:]] + [lambda m=m: ask_other(r, m) for m in ms]
        if rest:
            with cf.ThreadPoolExecutor(len(rest)) as ex:
                spent += sum(ex.map(lambda f: f(), rest))
        for q in QUESTION_NAMES:   # after the interventions answer exists; the signature is computed again from it
            if q in AFTER_INTERVENTIONS and done.get(f"{r['task_id']}|{q}", {}).get("sig") != sig(r["task_id"], q):
                spent += ask(r, q)
        return spent
    run_parallel(one, todo, cc.CFG["judge"]["parallel_calls"], label)
    for m, (ok, bad) in tally.items():
        if bad:
            print(f"{label}: human time from {m}: {ok} estimate(s), {bad} failed", flush=True)
    got = [x for x in jl(out_path) if x["key"].split("|")[1] in QUESTION_NAMES]
    kinds = {r["task_id"]: r["kind"] for r in rows}
    opener = lambda x: "subagent_labels" if kinds.get(x["task_id"]) == "subagent" else QUESTION_NAMES[0]   # noqa: E731  the call that writes the cache
    later = [x for x in got if x["question"] != opener(x) and not x.get("no_call") and x.get("rationale") != "nothing to label"]   # calls only
    if later:
        hit = sum(1 for x in later if x.get("cache_read", 0) > 0)
        print(f"{label}: {hit}/{len(later)} later question(s) read the task from the prompt cache", flush=True)


# ---------------------------------------------------------------- coverage: how well the judges could see each task

def coverage():
    """Task id -> flags on how well the judges could see the task, computed in code (no judge calls, 2026-11-26):
    tool (codex, claude_tag or claude_code: Codex logs do not record tool errors; Claude Tag threads are conversation
    only, with conversation_only, two_agents (two Claude ids replied) and other_people_messages), turns, turns_without_transcript (the judges saw
    only the opening message of these), shown_share (the share of the task's transcript, in characters, that fits in
    the one-question judges' block; the transcript is already capped per piece and per turn when stored), and, for
    targets of the outcome judge, days_of_evidence and full_window (days of later logs it could look at), and
    failed_judgements: the questions (or "outcome", "outcome stage 2") the judge gave up on for this task."""
    rows, turns, text = task_turns()
    order, pos = unit_turn_order()
    task_of_turn = {i: r for r in rows for i in r["episode_ids"]}
    agents = {a["id"]: a for a in jl(AGENTS)} if os.path.exists(AGENTS) else {}
    lv = lasting_verdicts() if os.path.exists(LASTING1) else {}
    stored = {x["id"] for x in jl(FULLTEXT) if x.get("pieces") or x.get("text")}
    gave_up = collections.defaultdict(list)   # judgements recorded as failed (the judge gave up on them)
    for x in jl(QUESTIONS):
        if x.get("failed"):
            gave_up[x["task_id"]].append(x["question"])
    for x in jl(LASTING1):
        for t in x.get("failed_tasks") or []:
            gave_up[t].append("outcome")
    for x in jl(LASTING2):
        if x.get("failed"):
            gave_up[x["key"]].append("outcome stage 2")
    slack = {x["session"][:8]: x for root in cc.roots() for x in jl(os.path.join(root, "slack_threads.jsonl"))}
    out, gone = {}, left_out(rows)
    for r in rows:
        if r["task_id"] in gone:   # left out of everything (2026-12-01)
            continue
        st = {}
        task_block(r, rows, turns, text, order, pos, task_of_turn, st)
        a = agents.get(r["unit"]) if r["kind"] == "subagent" else None
        codex = r["session"].startswith("x") or bool(a and a.get("kind") == "codex_exec")
        v = lv.get(r["task_id"]) or {}
        th = slack.get(r["session"][:8]) if r["kind"] == "session" and conversation_only(r["session"]) else None
        extra = dict(conversation_only=True, two_agents=bool(th and th.get("two_agents")),
                     other_people_messages=(th or {}).get("other_people_messages", 0)) if conversation_only(r["session"]) else {}
        out[r["task_id"]] = dict(task_id=r["task_id"], tool="claude_tag" if extra else "codex" if codex else "claude_code", **extra,
                                 turns=len(r["episode_ids"]),
                                 turns_without_transcript=sum(not turns[i].get("pieces") and i not in stored for i in r["episode_ids"]),
                                 shown_share=st["shown_share"], days_of_evidence=v.get("days_of_evidence"),
                                 full_window=v.get("full_window"), failed_judgements=sorted(set(gave_up.get(r["task_id"], []))))
    return out


def step_coverage():
    """work/coverage.jsonl: the coverage flags of every task (no judge calls)."""
    cv = coverage()
    with open(COVERAGE, "w") as fh:
        for x in cv.values():
            fh.write(json.dumps(x) + "\n")
    n = len(cv) or 1
    print(f"coverage: {len(cv)} task(s); codex {sum(x['tool'] == 'codex' for x in cv.values())}; "
          f"claude_tag {sum(x['tool'] == 'claude_tag' for x in cv.values())}; with a turn missing its transcript "
          f"{sum(x['turns_without_transcript'] > 0 for x in cv.values())}; trimmed for the question judges "
          f"{sum(x['shown_share'] < 1 for x in cv.values())} ({100 * sum(x['shown_share'] < 1 for x in cv.values()) / n:.0f}%)", flush=True)


# ---------------------------------------------------------------- doctor: checks on the data, no judge calls

DOCTOR = os.path.join(W, "doctor.json")


def doctor():
    """Checks that should hold on any run, from the files in work/ and the raw transcripts (2026-11-26, after four
    pipeline bugs were found by reading judge inputs against raw logs). Numbers only. Each check: value, expected, ok."""
    checks = []

    def check(name, value, ok, expected, note=""):
        checks.append(dict(check=name, value=value, expected=expected, ok=bool(ok), note=note))

    eps = episodes()
    by_id = {e["id"]: e for e in eps}
    full = {x["id"]: x for x in jl(FULLTEXT)}
    # 1. turns <-> transcripts: every turn has a transcript, and the transcript holds the turn's opening message
    no_tx = [i for i in by_id if not (full.get(i) or {}).get("pieces") and not (full.get(i) or {}).get("text")]
    check("turns without a transcript", len(no_tx), not no_tx, 0)
    norm = lambda s: " ".join((s or "").split())[:80]
    misaligned = [i for i, e in by_id.items() if (full.get(i) or {}).get("pieces") and norm(e["prompt"])
                  and not any(norm(e["prompt"]) in norm(b) or norm(b)[:60] in norm(e["prompt"]) for _, _, b in full[i]["pieces"][:8])]
    check("turns whose transcript does not start with their opening message", len(misaligned), not misaligned, 0,
          "the turn cut (extract) and the transcript split (fulltext) disagree")
    # 2. what reached the transcripts: no raw image data, no unknown piece kinds, the person's messages kept as theirs
    pieces = [(i, k, b) for i, x in full.items() for k, _, b in x.get("pieces") or []]
    b64 = sum(1 for _, k, b in pieces if any(is_base64(m.group()) for m in BASE64_RUN.finditer(b)))
    check("pieces holding a long base64 run", b64, b64 == 0, 0, "image or binary data reaching the judges")
    unknown = sorted({k for _, k, _ in pieces} - set(TIER_OF))
    check("piece kinds the trimming does not know", len(unknown), not unknown, 0, ", ".join(unknown))
    person = {e["id"] for e in eps if e.get("initiator", "person") == "person"}
    check("turns started by the person", len(person), True, "> 0", "compare with the census and with earlier runs")
    # 2b. kinds of log records with text that nobody has reviewed (tools/census.py): a newer Claude Code may add some
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("census", os.path.join(cc.HERE, "tools", "census.py"))
        census = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(census)
        roots = [os.path.dirname(r) for r in transcript_roots() if os.path.basename(r) == "projects"]
        n, chars, _ = census.census(roots)
        new_kinds = sorted(k for k in n if chars[k] and k not in census.HANDLING and not k.startswith(("origin:", "turnOrigin:")))
        check("log record kinds with text the pipeline has not reviewed", len(new_kinds), not new_kinds, 0,
              ", ".join(f"{k} ({n[k]})" for k in new_kinds[:12]))
    except Exception as ex:   # noqa: BLE001  the census is a check, never a reason to stop
        check("log record census", "not run", False, "run", str(ex)[:200])
    # 3. tasks cover turns exactly
    rows = jl(TASKS)
    if rows:
        sess = [r for r in rows if r["kind"] == "session"]
        held = collections.Counter(i for r in sess for i in r["episode_ids"])
        unread = not_judged_turns()
        gone = set(unread)
        missing = [i for i in by_id if held[i] == 0 and i not in gone]
        twice = [i for i, n in held.items() if n > 1]
        check("turns in no session task", len(missing), not missing, 0, f"{len(gone)} left out, not judged ({sum(1 for i in gone if unread.get(i) == 'refusal')} declined by the judge model)" if gone else "")
        check("turns in more than one task", len(twice), not twice, 0)
        agents = jl(AGENTS)
        runs = {a["id"] for a in agents}
        sub_units = collections.Counter(r["unit"] for r in rows if r["kind"] == "subagent")
        check("sub-agent runs with more than one task", sum(n > 1 for n in sub_units.values()), all(n == 1 for n in sub_units.values()), 0)
        check("sub-agent runs without a task", len(runs - set(sub_units)), True, "small",
              "runs without a readable transcript are left out")
        unlabelled = [r["task_id"] for r in rows if r["kind"] == "subagent" and r.get("subtask") is None]
        asked_any = {x["task_id"] for x in jl(QUESTIONS)}
        check("sub-agent tasks asked but not labelled", sum(t in asked_any for t in unlabelled), not any(t in asked_any for t in unlabelled), 0)
        # 5. judge answers: every task asked has every question, answers in range, failures counted
        q = {}
        for x in jl(QUESTIONS):
            q[x["key"]] = x
        asked = {x["task_id"] for x in q.values()}
        scope = json.load(open(QUESTION_SCOPE)) if os.path.exists(QUESTION_SCOPE) else sorted(asked)
        ids = {r["task_id"] for r in rows} - left_out(rows)
        scope = ids if scope is None else set(scope) & ids   # every task the questions step was meant to cover
        gaps = sum(1 for t in scope for name in QUESTION_NAMES if f"{t}|{name}" not in q)
        check("questions missing on tasks the questions step covers", gaps, gaps == 0, 0,
              "a task with no answer at all counts too (2026-11-27)")
        failed = collections.Counter(x["question"] for x in q.values() if x.get("failed"))
        declined = sum(1 for x in q.values() if x.get("failed") and x.get("not_judged") == "refusal")
        check("questions the judge gave up on", sum(failed.values()), True, "small",
              dict(failed) and json.dumps(dict(failed)) + (f"; {declined} declined by the judge model" if declined else ""))
        nulls = sum(1 for x in q.values() if not x.get("no_call") and not x.get("failed") and x.get("value") is None)
        check("answered questions with no value", nulls, nulls == 0, 0)
        # 6. blocks: a trimmed block should use most of its budget
        if asked:
            _, turns, text = task_turns()
            order, pos = unit_turn_order()
            tot = {i: r for r in rows for i in r["episode_ids"]}
            by_t = {r["task_id"]: r for r in rows}
            under = 0
            stale = [t for t in asked if any(i not in turns for i in by_t[t]["episode_ids"])]
            check("tasks whose turns are not in the current transcripts", len(stale), not stale, 0,
                  "the tasks were cut on older turns: run the tasks step again")
            for t in asked:
                if t in stale:
                    continue
                st = {}
                b, _ = task_block(by_t[t], rows, turns, text, order, pos, tot, st)
                cap = Q_SUB_CAP if by_t[t]["kind"] == "subagent" else Q_TASK_CAP
                under += st["shown_share"] < 1 and len(b) < 0.8 * cap
            check("trimmed task blocks using under 80% of their budget", under, under == 0, 0, "the trimming left out more than it had to")
        # 7. outcome judge: every target on a judged day has a verdict; finishing tasks dropped
        v = lasting_verdicts() if os.path.exists(LASTING1) else {}
        if v:
            days = {by_t[t]["start"][:10] for t in v if t in by_t} if asked else {r["start"][:10] for r in rows if r["task_id"] in v}
            targets = [r["task_id"] for r in lasting_targets(rows) if r["start"][:10] in days]
            no_v = [t for t in targets if t not in v]
            failed1 = {t for x in jl(LASTING1) for t in x.get("failed_tasks") or []}
            check("outcome targets on judged days without a verdict", len(set(no_v) - failed1), not (set(no_v) - failed1), 0,
                  f"{len(failed1)} given up" if failed1 else "")
            check("finishing tasks dropped by the code", sum(bool(x.get("finished_in_dropped")) for x in v.values()), True, "few",
                  "each is a judge naming a task that is not later; read them if many")
    fails = jl(FAILURES)
    check("failed judge attempts", len(fails), True, "small", f"${sum(x.get('cost', 0) or 0 for x in fails):.2f}" if fails else "")
    led = jl(LEDGER)
    if led:   # the cost on the judge records should all be in the ledger of answered requests (analysis_cost)
        gap = round(sum(judge_cost().values()) - sum(r.get("cost") or 0.0 for r in led), 2)
        check("dollars on judge records that the ledger of API answers does not have", max(gap, 0.0), gap <= 0.01, "0",
              "part of this folder was judged before the ledger existed" if gap > 0.01 else "")
    return checks


def step_doctor():
    """work/doctor.json and a table of the checks (no judge calls). A FLAG means something to look at before trusting
    the results; numbers only, so it can go in the export."""
    cs = doctor()
    with open(DOCTOR, "w") as fh:
        json.dump(cs, fh, indent=1)
    for c in cs:
        print(f"doctor: {'ok  ' if c['ok'] else 'FLAG'} {c['check']}: {c['value']} (expected {c['expected']})" + (f" — {c['note']}" if c["note"] else ""), flush=True)
    print(f"doctor: {sum(not c['ok'] for c in cs)} flag(s)", flush=True)


# ---------------------------------------------------------------- outputs, per person per week (judges/outputs.md)

OUTPUTS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["outputs"],
                  "properties": {"outputs": {"type": "array", "items": {
                      "type": "object", "additionalProperties": False, "required": ["id", "title", "tasks"],
                      "properties": {"id": {"type": "string"}, "title": {"type": "string"},
                                     "tasks": {"type": "array", "items": {"type": "integer"}}}}}}}


def week_of(ts):
    """Calendar week (Monday to Sunday, UTC) of a timestamp, as '2026-W47'."""
    y, w, _ = cc.P(ts).isocalendar()
    return f"{y}-W{w:02d}"


def output_line(r, n, names, project, files, link):
    first = (r.get("first_prompt") or "").replace("\n", " ")
    return (f"{n} | {r['start']} | {r['session']} | {r['subtask']} {names.get(r['subtask'], '')} | {r['prompts']} | "
            f"{float(r['agent_min']):.0f} | {project or '-'} | {', '.join(files) or '-'} | {link} | {r['title']} | {first}")


REPAIR_SHARE = 0.1   # outputs: an answer with up to this share of the week's tasks missing, repeated or unknown is repaired


def repair_partition(outs, rs):
    """The outputs answer made a partition of the week's tasks 1..len(rs) (2026-12-03: on weeks of hundreds of tasks the
    judge dropped or repeated a number on every attempt, and the week was lost). A number outside 1..N is dropped; a
    repeated one stays in the first output that has it; a missing one becomes an output of its own. Outputs left with
    no task are dropped. Returns (outputs, how many numbers were missing, repeated or unknown)."""
    n, seen, fixed, out = len(rs), set(), 0, []
    for o in outs:
        keep = []
        for i in o.get("tasks") or []:
            if not isinstance(i, int) or isinstance(i, bool) or not 1 <= i <= n or i in seen:
                fixed += 1
                continue
            seen.add(i)
            keep.append(i)
        if keep:
            out.append(dict(o, tasks=keep))
    missing = [i for i in range(1, n + 1) if i not in seen]
    out += [dict(id="new", title=rs[i - 1]["title"], tasks=[i]) for i in missing]
    return out, fixed + len(missing)


def merge_linked(outs, number, links):
    """A task that the task judge says carries on another task (continues_task) goes in that task's output: if the two
    landed in different outputs of the same week, the outputs are merged (into the earlier one). Returns the number of
    merges."""
    fixes = 0
    for a, b in links:   # task numbers within this week
        oa = next(o for o in outs if a in o["tasks"])
        ob = next(o for o in outs if b in o["tasks"])
        if oa is not ob:
            keep, drop = (oa, ob) if min(oa["tasks"]) <= min(ob["tasks"]) else (ob, oa)
            keep["tasks"] = sorted(keep["tasks"] + drop["tasks"])
            if keep["id"] == "new" and drop["id"] != "new":
                keep["id"] = drop["id"]
            outs.remove(drop)
            fixes += 1
    return fixes


def step_outputs():
    """Group each week's session tasks (Monday to Sunday) into outputs: one deliverable or question, at the level the
    researcher would name it to a colleague. Weeks run in order; each sees last week's outputs, and an output that
    carries on keeps its id. Sub-agent tasks follow the task that launched them (output_of_task)."""
    all_rows = jl(TASKS)
    if not any(r["kind"] == "session" for r in all_rows):
        raise SystemExit("outputs: run the tasks step first")
    gone = left_out(all_rows)
    rows = [r for r in all_rows if r["kind"] == "session" and r["task_id"] not in gone]
    need_fulltext()
    import hashlib
    names, system = onet_names(), judge_prompt("outputs")
    project = {x["session"][:8]: x.get("project") for x in jl(SESSION_INFO)}
    eps = {e["id"]: e for e in episodes()}
    by_id = {r["task_id"]: r for r in rows}
    files_of = lambda r: [f for f, _ in collections.Counter(os.path.basename(str(f)) for i in r["episode_ids"]
                                                            for f in eps.get(i, {}).get("edited") or []).most_common(5)]
    weeks = collections.defaultdict(list)
    for r in sorted(rows, key=lambda r: (r["start"], r["task_id"])):
        weeks[week_of(r["start"])].append(r)
    done = {x["week"]: x for x in jl(OUTPUTS)}
    kept, prev, output_of, counter, spent = [], [], {}, 0, 0.0
    every = {}   # output id -> its title and last task so far, for older outputs a link points to
    print(f"outputs: {len(rows)} session task(s) in {len(weeks)} week(s)", flush=True)
    for wk in sorted(weeks):
        rs = weeks[wk]
        num = {r["task_id"]: n for n, r in enumerate(rs, 1)}
        links, lines = [], []
        for n, r in enumerate(rs, 1):
            ct, cs = r.get("continues_task"), r.get("continues_session")
            if ct in num:
                link = f"carries on task {num[ct]}"
                links.append((num[ct], n))
            elif ct in output_of:
                link = f"carries on output {output_of[ct]}"
            elif cs:
                link = f"its session continues session {cs}"
            else:
                link = "-"
            lines.append(output_line(r, n, names, project.get(r["session"]), files_of(r), link))
        # an output older than last week that a task's link points to is listed too, so the judge can use its id
        older = sorted({output_of[r["continues_task"]] for r in rs if r.get("continues_task") in output_of} - {o["id"] for o in prev})
        older = [dict(id=i, title=every[i]["title"], last_line=every[i]["last_line"]) for i in older]
        show = lambda os_: "\n".join(f"{o['id']} | {o['title']} | {o['last_line']}" for o in os_)
        head = ("LAST WEEK'S OUTPUTS:\n" + (show(prev) or "(none)")
                + (f"\n\nOLDER OUTPUTS THAT A TASK BELOW CARRIES ON:\n{show(older)}" if older else "")
                + f"\n\nTHIS WEEK'S TASKS ({wk}):\n")
        prompt = head + "\n".join(lines)
        sig = hashlib.sha256((system + prompt).encode()).hexdigest()[:16]
        old_ids = {o["id"] for o in prev + older}
        if wk in done and done[wk].get("sig") == sig:
            rec = done[wk]
        else:
            if wk in done:
                supersede("outputs", [done[wk]])
            gave_up, repaired = False, 0
            if len(rs) == 1 and not prev:   # nothing to group: no call
                outs, cost = [dict(id="new", title=rs[0]["title"], tasks=[1])], 0.0
            else:
                def once():
                    out, cost = judge_call(system, OUTPUTS_SCHEMA, prompt)
                    outs, repaired = repair_partition(out["outputs"], rs)
                    if repaired > REPAIR_SHARE * len(rs):
                        raise RuntimeError(f"task numbers are not a partition: {repaired} of {len(rs)} tasks missing, repeated or unknown")
                    used = [o["id"] for o in outs if o["id"] != "new"]
                    if any(i not in old_ids for i in used) or len(used) != len(set(used)):
                        raise RuntimeError(f"unknown or repeated output ids {used}")
                    return outs, cost, repaired
                try:
                    outs, cost, repaired = with_retries(once, f"outputs for {wk}", f"outputs:{wk}|{sig}")
                    if repaired:
                        print(f"outputs: {wk}: {repaired} of {len(rs)} task numbers missing or repeated in the answer, repaired", flush=True)
                except GaveUp as ex:   # each task its own output, marked failed
                    print(f"outputs: {ex}; each task of {wk} is its own output", flush=True)
                    outs, cost, gave_up = [dict(id="new", title=r_["title"], tasks=[i]) for i, r_ in enumerate(rs, 1)], 0.0, ex.why
            fixes = merge_linked(outs, num, links)
            for o in sorted(outs, key=lambda o: min(o["tasks"])):
                if o["id"] == "new":
                    counter += 1
                    o["id"] = f"O{counter:04d}"
            rec = dict(week=wk, sig=sig, cost=cost, merged_by_link=fixes, **({"repaired_tasks": repaired} if repaired else {}), **(judged_by() if cost else {}), **({"failed": True, "not_judged": gave_up} if gave_up else {}),
                       outputs=[dict(id=o["id"], title=o["title"], carried=o["id"] in old_ids,
                                     task_ids=[rs[i - 1]["task_id"] for i in sorted(o["tasks"])]) for o in outs])
            spent += cost
        counter = max([counter] + [int(o["id"][1:]) for o in rec["outputs"]])
        kept.append(rec)
        for o in rec["outputs"]:
            for t in o["task_ids"]:
                output_of[t] = o["id"]
        prev = [dict(id=o["id"], title=o["title"],
                     last_line=output_line(by_id[o["task_ids"][-1]], "-", names, project.get(by_id[o["task_ids"][-1]]["session"]),
                                           files_of(by_id[o["task_ids"][-1]]), "-")) for o in rec["outputs"]]
        every.update({o["id"]: o for o in prev})
        with open(OUTPUTS, "w") as fh:   # after every week, so a failure later keeps the weeks already grouped
            for x in kept + [done[w] for w in sorted(done) if w > wk]:
                fh.write(json.dumps(x) + "\n")
    gone = [done[w] for w in sorted(done) if w not in weeks]   # weeks no longer in the data
    if gone:
        supersede("outputs", gone)
        with open(OUTPUTS, "w") as fh:
            for x in kept:
                fh.write(json.dumps(x) + "\n")
    n_out = len({o["id"] for rec in kept for o in rec["outputs"]})
    print(f"outputs: {n_out} output(s); {sum(o['carried'] for rec in kept for o in rec['outputs'])} carried over a week "
          f"boundary; {sum(rec['merged_by_link'] for rec in kept)} merge(s) by continuation link; usage this run ≈ ${spent:.2f}", flush=True)


def output_of_task():
    """Task id -> output id, for every task: session tasks from work/outputs.jsonl, sub-agent tasks through the task
    that launched them (parent_task, up the chain)."""
    out = {t: o["id"] for rec in jl(OUTPUTS) for o in rec["outputs"] for t in o["task_ids"]}
    rows = {r["task_id"]: r for r in jl(TASKS)}
    for tid, r in rows.items():
        p, seen = r, set()
        while p and p["task_id"] not in out and p.get("parent_task") and p["task_id"] not in seen:
            seen.add(p["task_id"])
            p = rows.get(p["parent_task"])
        if p and p["task_id"] in out:
            out[tid] = out[p["task_id"]]
    return out


# ---------------------------------------------------------------- sub-agent spans

def _first_ts(lines):
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("timestamp"):
            return d["timestamp"]
    return None


def _head_tail_lines(path, n=20, tail_bytes=1 << 20):
    """First n and last n complete lines, without loading the file (sub-agent transcripts can be gigabytes), and no
    further than the extraction snapshot."""
    size = cc.SNAPSHOT.get(path, os.path.getsize(path))
    with open(path, "rb") as fh:
        head = []
        for line in fh:
            if fh.tell() > size or len(head) >= n:
                break
            head.append(line.decode("utf-8", errors="replace"))
        fh.seek(max(0, size - tail_bytes))
        data = fh.read(size - max(0, size - tail_bytes))
    tail = data.decode("utf-8", errors="replace").split("\n")
    if size > tail_bytes:
        tail = tail[1:]   # the first piece may be a partial line
    return head, [x for x in tail if x.strip()][-n:]


def step_spans():
    """work/subagent_spans.csv: session, file, start, end of every sub-agent transcript of a session in the window."""
    load_snapshot()
    sessions = {e["session"] for e in episodes()}
    files = [f for root in cc.roots() for f in glob.glob(os.path.join(root, "*", "*", "subagents", "**", "*.jsonl"), recursive=True)]
    files += [f for fs in cc.EXTRA_SUBS.values() for f in fs]   # `codex exec` runs attached to the session that launched them
    rows = []
    for f in sorted(files):
        if os.path.basename(f).startswith("journal"):
            continue
        sid = next((k for k, fs in cc.EXTRA_SUBS.items() if f in fs), None) or f.split(os.sep + "subagents" + os.sep)[0].split(os.sep)[-1]
        if sid not in sessions:
            continue
        head, tail = _head_tail_lines(f)
        a, b = _first_ts(head), _first_ts(reversed(tail))
        if a and b:
            rows.append(dict(session=sid, file=os.path.basename(f), start=a, end=b))
    with open(SPANS, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["session", "file", "start", "end"])
        w.writeheader()
        w.writerows(rows)
    print(f"spans: {len(rows)} sub-agent transcript(s)")


# ---------------------------------------------------------------- main

STEPS = {"fulltext": step_fulltext, "tasks": step_tasks, "subagents": step_subagents, "questions": step_questions, "outputs": step_outputs,
         "lasting": step_lasting, "spans": step_spans, "coverage": step_coverage,
         "doctor": step_doctor}


def judge_cost():
    """Usage recorded by the judges so far, per step (what `claude -p` reported, at API list prices), plus the
    attempts that failed (work/judge_failures.jsonl)."""
    paths = {"tasks": [JUDGED_TASKS], "subagents": [JUDGED_SUB], "questions": [QUESTIONS], "outputs": [OUTPUTS],
             "lasting": [LASTING1], "lasting stage 2": [LASTING2],
             "failed attempts": [FAILURES], "superseded": [SUPERSEDED]}
    return {name: round(sum(r.get("cost", 0.0) or 0.0 for f in fs for r in jl(f)), 2) for name, fs in paths.items()}


def analysis_cost():
    """What the analysis itself cost, in total and by model: {usd, calls, from_api_usage, by_model: {model: {usd, calls,
    token counts}}}. Counted from the ledger of every judge request the API answered (work/judge_ledger.jsonl): the
    API's own token counts, priced at the list prices in study_config.json, so it follows the model and the company
    whose key was used. A results folder judged, even in part, before the ledger existed (2026-11-30) has judge records
    that cost more than its ledger shows: then the records' own costs are used, without token counts
    (from_api_usage false). The figure is at list prices: an organisation's discount or a batch rate is not known here."""
    recorded = sum(judge_cost().values())
    by = {}
    for r in jl(LEDGER):
        m = by.setdefault(r["model"], dict(usd=0.0, calls=0, **{k: 0 for k in LEDGER_TOKENS}))
        m["usd"] += r.get("cost") or 0.0
        m["calls"] += 1
        for k in LEDGER_TOKENS:
            m[k] += r.get(k) or 0
    from_api = bool(by) and sum(m["usd"] for m in by.values()) >= recorded - 0.005
    if not from_api:
        by = {}
        for f in JUDGE_FILES + (FAILURES, SUPERSEDED):
            for r in jl(f):
                if r.get("cost"):
                    m = by.setdefault(r.get("model") or judged_model(), dict(usd=0.0, calls=0))
                    m["usd"] += r["cost"]
                    m["calls"] += 1
    for m in by.values():
        m["usd"] = round(m["usd"], 4)
    return dict(usd=round(sum(m["usd"] for m in by.values()), 2), calls=sum(m["calls"] for m in by.values()), from_api_usage=from_api, by_model=by)


def judge_calls():
    """Judge records with a call so far, per file (for the run log)."""
    files = {"tasks": JUDGED_TASKS, "questions": QUESTIONS, "outputs": OUTPUTS, "lasting": LASTING1, "lasting stage 2": LASTING2,
             "failed attempts": FAILURES}
    n = {k: sum(1 for r in jl(f) if (r.get("cost") or 0) > 0) for k, f in files.items() if f}
    return n


def main(argv):
    steps = argv or list(STEPS)
    bad = [s for s in steps if s not in STEPS]
    if bad:
        raise SystemExit(f"unknown step(s) {bad}; steps are: {' '.join(STEPS)}")
    check_one_provider()
    for s in steps:
        print(f"=== {s}", flush=True)
        before, n_before, t0 = judge_cost(), judge_calls(), time.time()
        STEPS[s]()
        after, n_after = judge_cost(), judge_calls()
        with open(RUN_LOG, "a") as fh:   # for predicting cost and time from log size later (JUDGE_COSTS.md)
            fh.write(json.dumps(dict(step=s, at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                                     seconds=round(time.time() - t0, 1), parallel_calls=cc.CFG["judge"]["parallel_calls"],
                                     model=judge_model(), effort=cc.JUDGE_EFFORT,
                                     cost={k: round(after[k] - before.get(k, 0), 2) for k in after if after[k] != before.get(k, 0)},
                                     calls={k: n_after[k] - n_before.get(k, 0) for k in n_after if n_after[k] != n_before.get(k, 0)})) + "\n")
    c = judge_cost()
    print(f"judge usage so far: ${sum(c.values()):.2f} ({', '.join(f'{k} ${v:.2f}' for k, v in c.items())})")


if __name__ == "__main__":
    import sys
    main(sys.argv[1:])
