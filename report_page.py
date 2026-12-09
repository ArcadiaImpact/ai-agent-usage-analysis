"""report.html: the participant's own month as one interactive page, ending with what the share folder holds.

Standard library only, and the page loads nothing from the network: its styles, charts (inline SVG) and script are all
in the one file. facts() turns the joined task rows and the turns into the report's numbers; page() lays them out.
The report stays on the participant's machine, is not part of the share folder, and shows their task titles."""
import bisect
import collections
import datetime as dt
import html
import math
import os
import re
import statistics

AWAY_MIN = 15        # agent run time further than this from any message of the person counts as unattended
MIN_N = 5            # a percentage is printed only for this many tasks; below it the report prints "k of n"
MIN_TYPE = 3         # a task type needs this many tasks to get a dot on the attention map
MIN_MAP = 4          # and the map is drawn only with this many dots
RANK_TOP = 10   # task types listed in "Task types ranked by your time" before the button that shows the rest
WORKDAY_H = 8
SIZE_BINS = (("under 15 min", 0, 0.25), ("15 to 60 min", 0.25, 1), ("1 to 4 hours", 1, 4), ("over 4 hours", 4, 1e9))
BUCKETS = ("Decide", "Design", "Build", "Run", "Analyze", "Communicate")
LABELS = (("correct", "said the work was wrong"), ("redirect", "changed what you wanted"), ("specify", "added scope or information"),
          ("verify", "asked about the work"), ("status", "asked about progress"), ("approve", "gave a go-ahead"),
          ("other", "thanks, commands, settings"))   # the label and, in a few words, what such a message does
INTERVENTIONS = ("correct", "redirect", "specify", "verify")   # the labels counted as interventions (headline tiles, time horizon, "By kind of work")
# An intervention (the organiser, 2026-12-01): a follow-up the person typed that the judge labelled correct, redirect or
# verify, or specify when it answered a question the agent asked (answers_agent). Specify that only adds scope or the next
# piece of work is not one. IV_COUNT names the per-task count each label is read from (row field n_<count>).
IV_COUNT = dict(correct="correct", redirect="redirect", specify="specify_answers", verify="verify")
IV_WHAT = dict(specify="answered a question the agent asked")   # the legend's words where they differ from LABELS
UNCLASSIFIED = "Unclassified tasks"   # how every table names tasks the taxonomy has no task type for; their row is always the last one
FRICTION_TOP = 5   # task types listed under each friction count
MISTAKE_TOP = 5   # task types listed in "Where your agents make mistakes"
GATES = ("mistake", "changed_mind", "other")   # the intervention reasons judge's first choice (judges/questions/intervention_reasons.md)
TAXONOMY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "taxonomy_onet_ext.md")   # read for the attention map's descriptions
STARTERS = (("you", "You"), ("agent", "Your agents"), ("subagent", "Their sub-agents"), ("script", "A script or schedule"))


# ---------------------------------------------------------------- the numbers

def P(ts):
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))   # Python before 3.11 does not read a trailing Z


def done(r):
    return r.get("completion") == "yes"


def clean(r):
    """Completed, and the person never corrected or redirected the agent in it."""
    return done(r) and not (r.get("interventions") or 0)


def human_hours(r):
    """Hours a professional would need without AI: the panel's geometric mean when there is one."""
    return r.get("human_time_hours_geomean") or r.get("human_time_hours")


def iv_known(r):
    """The task's intervention counts are known: False where the judge gave up on its interventions question (refused
    every time, say). Such a task is left out of every intervention measure (rates, the time horizon, interventions
    per task) instead of counting as one with none (2026-12-03)."""
    return not r.get("iv_given_up")


def zero(r, kinds=INTERVENTIONS):
    """Completed with zero interventions: none of the person's follow-up messages counts as an intervention (IV_COUNT).
    kinds=("correct", "redirect") gives the count comparable with OpenAI's. Callers leave out tasks not iv_known."""
    return done(r) and not sum(r.get(f"n_{IV_COUNT[k]}") or 0 for k in kinds)


def counts(rs):
    """Per label, the person's follow-up messages in tasks rs; plus specify_answers, the specify messages that answered
    the agent (not a label of its own: kept out of totals over LABELS)."""
    out = {k: sum(r.get(f"n_{k}") or 0 for r in rs) for k, _ in LABELS}
    out["specify_answers"] = sum(r.get("n_specify_answers") or 0 for r in rs)
    return out


def horizon(rs, length, kinds=INTERVENTIONS):
    """The task length at which half the tasks are completed with zero interventions: where a logistic curve of that
    outcome on the log of task length crosses 50% (the team analysis's time horizon, fitted to one person). length(r)
    gives a task's length in hours. No value when there are too few tasks, when every task had the same outcome, or
    when the fitted share does not fall as tasks get longer."""
    pts = [(math.log(length(r)), 1.0 if zero(r, kinds) else 0.0) for r in rs if r.get("completion") and iv_known(r) and (length(r) or 0) > 0]
    out = dict(n=len(pts), hours=None, inside=False)
    if len(pts) < 10 or len({y for _, y in pts}) < 2:
        return out
    mean = sum(x for x, _ in pts) / len(pts)
    a = b = 0.0
    for _ in range(50):                       # Newton's method on intercept a and slope b, x centred on its mean
        g0 = g1 = h00 = h01 = h11 = 0.0
        for x, y in pts:
            x -= mean
            q = 1 / (1 + math.exp(-max(-30.0, min(30.0, a + b * x))))
            g0 += y - q
            g1 += (y - q) * x
            w = q * (1 - q)
            h00 += w
            h01 += w * x
            h11 += w * x * x
        det = h00 * h11 - h01 * h01
        if det < 1e-12:
            return out
        da, db = (h11 * g0 - h01 * g1) / det, (h00 * g1 - h01 * g0) / det
        a, b = a + da, b + db
        if abs(da) + abs(db) < 1e-9:
            break
    if b >= -1e-6:
        return dict(out, slope=b)
    x50 = mean - a / b
    xs = [x for x, _ in pts]
    return dict(out, slope=b, hours=math.exp(x50), inside=min(xs) <= x50 <= max(xs), shortest=math.exp(min(xs)), longest=math.exp(max(xs)))


def starter(r):
    if r["kind"] == "subagent":
        return "subagent" if (r.get("depth") or 1) >= 2 else "agent"
    return {"person": "you", "agent": "agent"}.get(r.get("initiator", "person"), "script")


def outcome(rs):
    j = [r for r in rs if r.get("completion")]
    jk = [r for r in j if iv_known(r)]   # clean and zero are shares of iv_judged: tasks with unknown intervention counts are out
    return dict(n=len(rs), judged=len(j), done=sum(done(r) for r in j), iv_judged=len(jk), iv_n=sum(iv_known(r) for r in rs),
                clean=sum(clean(r) for r in jk), zero=sum(zero(r) for r in jk), one_shot=sum(done(r) and not r.get("follow_ups") for r in j))


def uplift(rs):
    """Estimated labour uplift: human-equivalent hours over the person's active hours, for the tasks that have a size."""
    rs = [r for r in rs if human_hours(r)]
    est, mine = sum(human_hours(r) for r in rs), sum(r["human_active_min"] for r in rs) / 60
    return dict(n=len(rs), est_hours=est, human_hours=mine, ratio=est / mine if mine else None)


def group(rs):
    est = [human_hours(r) for r in rs if human_hours(r)]
    up = uplift([r for r in rs if done(r)])
    return dict(uplift_est=up["est_hours"], uplift_mine=up["human_hours"], agent_hours=sum(r["agent_min"] for r in rs) / 60,
                iv_agent_hours=sum(r["agent_min"] for r in rs if iv_known(r)) / 60,   # interventions per hour: known counts only
                cost=sum(r["cost_usd"] for r in rs), out_tok=sum(r["output_tokens"] for r in rs),
                est_median=statistics.median(est) if est else None, labels=counts(rs),
                uplift=up["ratio"],   # as the headline: completed tasks that have a size
                **outcome(rs))


def kinds(ses):
    """Kind of work -> task type -> task: what the table of the same name opens up into."""
    out = []
    for b in BUCKETS + ("None",):
        rs = [r for r in ses if r["bucket"] == b]
        if not rs:
            continue
        types = collections.defaultdict(list)
        for r in rs:
            types[(r.get("subtask") or "0", r.get("subtask_name") or "No matching task")].append(r)
        out.append(dict(name=b, **group(rs), types=[
            dict(code=code, name=name, **group(ts), tasks=[
                dict(title=r.get("title") or r["task_id"], start=r["start"][:10], est=human_hours(r), agent_min=r["agent_min"],
                     human_min=r["human_active_min"], follow_ups=r.get("follow_ups") or 0, interventions=r.get("interventions"), completion=r.get("completion"),
                     labels=counts([r]), cost=r["cost_usd"]) for r in sorted(ts, key=lambda r: r["start"])])
            for (code, name), ts in sorted(types.items(), key=lambda kv: (-len(kv[1]), kv[0]))]))
        # the taxonomy's middle level: kind of work (1) -> sub-category (1.4) -> task type (1.4.1), in code order
        subs = collections.defaultdict(list)
        for r in rs:
            subs[(r.get("subcat") or "0", r.get("subcat_name") or "")].append(r)
        of = lambda code: ".".join(code.split(".")[:2]) if code != "0" else "0"   # noqa: E731
        out[-1]["subcats"] = [dict(code=sc, name=nm, **group(ss), types=sorted((t for t in out[-1]["types"] if of(t["code"]) == sc), key=lambda t: t["code"]))
                              for (sc, nm), ss in sorted(subs.items())]
    return out


def attention(ses):
    """Task types ranked by the person's time on them. A type's time is its minutes of theirs per agent hour times its
    agent hours, so the ranking is oversight weighted by how much of that work there was."""
    total = sum(r["human_active_min"] for r in ses) or 1
    types = collections.defaultdict(list)
    for r in ses:
        types[(r.get("subtask_name") or "No matching task", r["bucket"])].append(r)
    out = []
    for (name, bucket), rs in types.items():
        mine, agent = sum(r["human_active_min"] for r in rs), sum(r["agent_min"] for r in rs) / 60
        out.append(dict(name=name, bucket=bucket, n=len(rs), human_min=mine, agent_hours=agent, share=mine / total,
                        touch=mine / agent if agent else None,
                        tasks=[dict(title=r.get("title") or r["task_id"], start=r["start"][:10], human_min=r["human_active_min"],
                                    agent_min=r["agent_min"], share=r["human_active_min"] / total)
                               for r in sorted(rs, key=lambda r: -r["human_active_min"])]))
    return sorted(out, key=lambda t: (t["name"] == "No matching task", -t["human_min"]))   # unclassified tasks last, whatever their time


def merged(ivs):
    out = []
    for a, b in sorted(ivs):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def outside(a, b, cover, starts):
    """The pieces of [a, b] that no interval of cover (merged, with its start times in starts) touches."""
    out, i = [], max(bisect.bisect_right(starts, a) - 1, 0)
    while a < b and i < len(cover):
        ca, cb = cover[i]
        if ca >= b:
            break
        if cb > a:
            if ca > a:
                out.append((a, ca))
            a = cb
        i += 1
    if a < b:
        out.append((a, b))
    return out


def away(eps):
    """Agent run time while the person was away: further than AWAY_MIN minutes from any message they sent, in any
    session. A turn's run window also holds time the agent sat idle or waited for the person, so each piece of a window
    counts for the share of the window the main agent was working (the kit does not keep working time by the second)."""
    pad = dt.timedelta(minutes=AWAY_MIN)
    cover = merged([P(e["ts"]) - pad, P(e["ts"]) + pad] for e in eps if e.get("initiator", "person") == "person")
    starts = [a for a, _ in cover]
    work = gone = longest = 0.0
    events = []
    for e in eps:
        spans = [(P(a), P(b)) for a, b in (e.get("main_spans") or e.get("spans") or [])]
        window = sum((b - a).total_seconds() for a, b in spans)
        if not window:
            continue
        busy = min(e["main_h"] * 3600 / window, 1.0)
        work += busy * window
        for a, b in spans:
            events += [(a, 1), (b, -1)]
            for pa, pb in outside(a, b, cover, starts):
                gone += busy * (pb - pa).total_seconds()
                longest = max(longest, busy * (pb - pa).total_seconds())
    n = peak = 0
    for _, d in sorted(events, key=lambda x: (x[0], x[1])):
        n += d
        peak = max(peak, n)
    return dict(run_hours=work / 3600, away_hours=gone / 3600, longest_hours=longest / 3600, peak=peak)


def concurrency(eps, agents):
    """How many agents were running at the same moment: main agents (one per turn in progress) and sub-agent runs.
    peak is the most at once; average is the mean number running over the time at least one was. Run windows can hold
    idle time, so both lean high."""
    def stats(spans):
        events = sorted([(a, 1) for a, _ in spans] + [(b, -1) for _, b in spans], key=lambda x: (x[0], x[1]))
        n = peak = 0
        busy = any_ = two = 0.0
        last = None
        for t, d in events:
            if last is not None and n > 0:
                dur = (t - last).total_seconds()
                busy += n * dur
                any_ += dur
                two += dur if n >= 2 else 0.0
            n += d
            peak = max(peak, n)
            last = t
        return dict(peak=peak, average=busy / any_ if any_ else None, hours_any=any_ / 3600, hours_two=two / 3600)
    main = [(P(a), P(b)) for e in eps for a, b in (e.get("main_spans") or e.get("spans") or [])]
    sub = [(P(a), P(b)) for x in agents for a, b in (x.get("spans") or ([[x["start"], x["end"]]] if x.get("start") and x.get("end") else []))]
    return dict(all=stats(main + sub), main=stats(main))


def with_subagents(ses):
    """Tasks that launched sub-agents next to tasks that did not, for each kind of work. A difference in completion is
    an association: the tasks people hand to sub-agents are not the same tasks as the rest."""
    def pair(name, rs):
        w, wo = outcome([r for r in rs if r.get("subagents")]), outcome([r for r in rs if not r.get("subagents")])
        both = w["judged"] >= MIN_N and wo["judged"] >= MIN_N
        return dict(name=name, used=w, not_used=wo, gap=(w["done"] / w["judged"] - wo["done"] / wo["judged"]) if both else None)
    return dict(kinds=[pair(b, rs) for b in BUCKETS + ("None",) for rs in [[r for r in ses if r["bucket"] == b]] if rs], all=pair("All tasks", ses),
                tasks=sum(1 for r in ses if r.get("subagents")))


def why(ses, reasons):
    """Why the person stepped in, from the intervention reasons judge (skill_run.intervention_reasons): the messages it
    classified in these tasks, counted by gate and, for agent mistakes, by task type of the taxonomy. Each message
    counts once; a mistake is named by its main leaf. None when the run has no such answers (a run from before the
    judge existed)."""
    if not reasons:
        return None
    ids = {r["task_id"] for r in ses}
    msgs = [m for m in reasons["messages"] if m["task_id"] in ids and m["gate"] in GATES]

    def row(ms, **more):
        c = collections.Counter(m["label"] for m in ms)
        return dict(n=len(ms), tasks=len({m["task_id"] for m in ms}), labels={k: c.get(k, 0) for k in INTERVENTIONS}, **more)
    # a task's messages with their reasons, for an organiser's own copy (page(titles=True))
    leaf = {c: (branch, name) for branch, leaves in reasons["tree"] for c, name in leaves}
    by_task = collections.defaultdict(list)
    for m in msgs:
        by_task[m["task_id"]].append(m)
    order = lambda m: (m["k"] == "next", int(m["k"]) if m["k"].isdigit() else 0)   # noqa: E731  the task's messages in turn order

    def task(r):
        ms = by_task[r["task_id"]]
        return row(ms, gates={g: sum(m["gate"] == g for m in ms) for g in GATES}, title=r.get("title") or r["task_id"], start=r["start"][:10], messages=[
            dict(k=m["k"], label=m["label"], gate=m["gate"], code=m["primary"] if m["gate"] == "mistake" else None,
                 branch=leaf.get(m["primary"], (None, None))[0] if m["gate"] == "mistake" else None,
                 name=leaf.get(m["primary"], (None, None))[1] if m["gate"] == "mistake" else None,
                 also=[(c, leaf[c][1]) for c in m.get("secondary") or [] if c in leaf] if m["gate"] == "mistake" else [])
            for m in sorted(ms, key=order)])
    # the task types where the person most often stepped in because of an agent mistake, most mistakes first
    wrong = collections.defaultdict(list)
    for m in msgs:
        if m["gate"] == "mistake":
            wrong[m["task_id"]].append(m)
    of_type = collections.defaultdict(list)
    for r in ses:
        of_type[(r.get("subtask") or "0", r.get("subtask_name") or "No matching task", r["bucket"])].append(r)
    types = []
    for (code, name, bucket), ts in of_type.items():
        hit = [r for r in ts if r["task_id"] in wrong]
        ms = [m for r in hit for m in wrong[r["task_id"]]]
        if ms:
            c = collections.Counter(m["primary"] for m in ms)
            types.append(dict(row(ms), code=code, name=name, bucket=bucket, of=len(ts),
                              leaves=[dict(code=k, name=leaf.get(k, (None, k))[1], n=n) for k, n in sorted(c.items(), key=lambda kv: -kv[1])],
                              items=sorted((task(r) for r in hit), key=lambda t: (-t["gates"]["mistake"], t["start"]))))
    types.sort(key=lambda t: (-t["n"], -t["tasks"], t["code"]))
    return dict(row(msgs), gates={g: sum(m["gate"] == g for m in msgs) for g in GATES},
                mistake_tasks=len(wrong), mistake_types=types)


def turn_friction(e):
    """One turn's friction counts that come from its log detail (ccusage.py): permission prompts the person answered,
    tool calls a rule blocked, compactions, replies a model safety filter stopped."""
    d = e.get("detail") or {}
    perm, safety = d.get("permission") or {}, d.get("safety") or {}
    return dict(asked=sum(v for k, v in perm.items() if k.split(":")[1:2] and k.split(":")[1].startswith("user")),
                denied=sum(v for k, v in perm.items() if k.startswith("reject:config")),
                compactions=d.get("compactions") or 0, model_stops=safety.get("model_stop", 0) + safety.get("model_hard", 0))


def friction(ses, eps):
    """The friction counts, and for each the task types of the taxonomy where it happens most (most first, every type
    with at least one). Counts from the log detail are None when the logs were read without it."""
    has_detail = any(e.get("detail") for e in eps)
    kind = {eid: (r.get("subtask") or "0", r.get("subtask_name") or "No matching task") for r in ses for eid in r["episode_ids"]}
    total, by = collections.Counter(), collections.defaultdict(collections.Counter)
    for r in ses:
        for k in ("interrupts", "tool_errors"):
            total[k] += r[k]
            by[k][(r.get("subtask") or "0", r.get("subtask_name") or "No matching task")] += r[k]
    for e in eps:
        for k, n in turn_friction(e).items():
            total[k] += n
            if e["id"] in kind:
                by[k][kind[e["id"]]] += n
    keys = ("interrupts", "tool_errors", "asked", "denied", "compactions", "model_stops")
    out = {k: total[k] if has_detail or k in ("interrupts", "tool_errors") else None for k in keys}
    out["types"] = {k: [dict(code=c, name=nm, n=n) for (c, nm), n in sorted(by[k].items(), key=lambda kv: (-kv[1], kv[0])) if n] for k in keys if out[k]}
    return out


def runtime_hours(eps):
    """Agent runtime for the workdays figure, as OpenAI counts it: the time between consecutive log records with gaps
    over 30 minutes left out, summed over main agents and sub-agents, for interactive use only (turns a script or a
    schedule started are left out). Turns read by an older kit have no runtime: their working time and waits stand in."""
    def one(e):
        if e.get("runtime_h") is not None:
            return e["runtime_h"]
        return sum(e[k][x] for k in ("main_split", "sub_split") for x in ("working", "waiting_jobs", "waiting_you"))
    return sum(one(e) for e in eps if e.get("initiator", "person") not in ("script", "schedule"))


def facts(rows, eps, agents, human_min, judge_cost=None, window_days=None, reasons=None, left_out=None, not_judged=None):
    """Everything the report prints. rows: skill_run.joined(); eps, agents: the turns and sub-agent runs of the work
    folder; human_min: pipeline.human_minutes_all(eps). Task counts and rates use session tasks unless a line says
    otherwise: a sub-agent's time and cost are already inside the task that launched it. reasons: the intervention
    reasons judge's answers (skill_run.intervention_reasons); without them the page leaves the reasons table out."""
    ses = [r for r in rows if r["kind"] == "session"]
    agent_h = sum(r["agent_min"] for r in ses) / 60
    human_h = sum(r["human_active_min"] for r in ses) / 60
    cost = sum(r["cost_usd"] for r in ses)
    days = collections.defaultdict(lambda: [0.0, 0.0])
    for e in eps:
        d = days[e["ts"][:10]]
        d[0] += e["main_h"] + e["sub_h"]
        d[1] += human_min.get(e["id"], 0.0) / 60
    span = sorted(days)
    daily = []
    if span:
        d, last = dt.date.fromisoformat(span[0]), dt.date.fromisoformat(span[-1])
        while d <= last:
            daily.append((d.isoformat(), *days.get(d.isoformat(), (0.0, 0.0))))
            d += dt.timedelta(days=1)
    active = sum(1 for _, a, h in daily if a or h)
    days_all = window_days or len(daily)      # calendar days of the window; without it, first to last day with activity
    runtime = runtime_hours(eps)
    est = [human_hours(r) for r in ses if human_hours(r)]

    finished = [r for r in rows if done(r)]
    subs = [r for r in rows if r["kind"] == "subagent"]
    # the judges give sub-agent tasks no completion verdict today, so with sub-agent tasks in the logs the split is of
    # all tasks; it becomes "of completed tasks" by itself once they have one
    by_who = finished if finished and (not subs or any(r.get("completion") for r in subs)) else rows
    who = collections.Counter(starter(r) for r in by_who)

    types = collections.defaultdict(list)
    for r in ses:
        types[(r.get("subtask") or "0", r.get("subtask_name") or "No matching task")].append(r)
    touch = [dict(code=c, name=k, n=len(v), touch=sum(r["human_active_min"] for r in v) / (sum(r["agent_min"] for r in v) / 60))
             for (c, k), v in types.items() if len(v) >= MIN_TYPE and c != "0" and k != "No matching task" and sum(r["agent_min"] for r in v) > 0]
    touch.sort(key=lambda p: -p["n"])

    costs = sorted((r["cost_usd"] for r in ses), reverse=True)
    top = costs[:max(1, math.ceil(len(costs) / 10))] if costs else []
    with_est = [r for r in ses if human_hours(r)]
    by_model = collections.Counter()
    for r in ses:
        by_model[r.get("model") or "unknown"] += r["cost_usd"]
    labels = counts(ses)
    iv_agent_h = sum(r["agent_min"] for r in ses if iv_known(r)) / 60   # the corrections rate's hours: tasks whose counts are known
    main_h, sub_h = sum(e["main_h"] for e in eps), sum(e["sub_h"] for e in eps)
    turn_cost = sum(e["cost"] for e in eps)

    return dict(
        window=(span[0], span[-1]) if span else None, sessions=len({r["session"] for r in ses}), tasks=len(ses),
        subagent_tasks=len(rows) - len(ses), left_out=dict(left_out or {}), not_judged=dict(not_judged or {}), active_days=active, agent_hours=agent_h, human_hours=human_h,
        ratio=agent_h / human_h if human_h else None,
        # OpenAI's definition: eight hours of agent runtime are one agent workday; a researcher has one workday per calendar day
        runtime_hours=runtime, window_days=days_all, workdays=runtime / WORKDAY_H / days_all if days_all else None,
        workdays_working_active=agent_h / WORKDAY_H / active if active else None,   # the earlier figure: working time over active days
        all=outcome(ses), horizon_agent=horizon(ses, lambda r: r["agent_min"] / 60), horizon_est=horizon(ses, human_hours),
        uplift_done=uplift([r for r in ses if done(r)]), uplift_all=uplift(ses), est_hours=sum(est), est_tasks=len(est), est_median=statistics.median(est) if est else None,
        est_models=max((r.get("human_time_models") or 0 for r in ses), default=0),
        daily=daily,
        who=dict(of="completed" if by_who is finished else "all", n=len(by_who), **{k: who.get(k, 0) for k, _ in STARTERS}),
        sub_time_share=sub_h / (main_h + sub_h) if main_h + sub_h else None,
        sub_cost_share=min(sum(a.get("cost") or 0 for a in agents) / turn_cost, 1.0) if turn_cost else None,
        subagent_runs=len(agents), away=away(eps), concurrency=concurrency(eps, agents), with_subagents=with_subagents(ses),
        buckets=kinds(ses),
        sizes=[dict(name=name, **outcome([r for r in with_est if lo <= human_hours(r) < hi])) for name, lo, hi in SIZE_BINS],
        touch=touch, touch_all=human_h * 60 / agent_h if agent_h else None, attention=attention(ses),
        biggest=[dict(title=r.get("title") or r["task_id"], est=human_hours(r), agent_min=r["agent_min"], human_min=r["human_active_min"],
                      follow_ups=r.get("follow_ups") or 0,
                      interventions=r.get("interventions"), completion=r.get("completion"))
                 for r in sorted(with_est, key=lambda r: -human_hours(r))[:5]],
        labels=labels, labelled=sum(labels[k] for k, _ in LABELS),
        why=why(ses, reasons),
        corrections_per_agent_hour=(labels["correct"] + labels["redirect"]) / iv_agent_h if iv_agent_h else None,
        cost=cost, cost_per_done=cost / sum(done(r) for r in ses) if any(done(r) for r in ses) else None,
        cost_per_est_hour=sum(r["cost_usd"] for r in with_est) / sum(est) if est else None,
        top_share=sum(top) / cost if cost else None, top_n=len(top),
        out_tok_median=statistics.median([r["output_tokens"] for r in ses]) if ses else None, out_tok=sum(r["output_tokens"] for r in ses),
        by_model=by_model.most_common(),
        friction=friction(ses, eps),
        judge_cost=judge_cost)


# ---------------------------------------------------------------- words for numbers

def hrs(h):
    if h is None:
        return "n/a"
    return f"{h * 60:.0f} min" if h < 1 else f"{h:.1f} h" if h < 10 else f"{h:,.0f} h"


def long_hrs(h):
    """A length of time in words, for a sentence: '153 hours', '1.4 hours', '55 minutes'."""
    if h is None:
        return "n/a"
    if h < 1:
        m = round(h * 60)
        return f"{m} minute{'' if m == 1 else 's'}"
    return f"{h:.1f} hours" if h < 10 else f"{h:,.0f} hours"


def usd(v):
    if v is None:
        return "n/a"
    return f"${v:,.2f}" if v < 1 else f"${v:,.0f}"  # whole dollars; cents only under $1


def share(k, n):
    """A percentage only when there are enough tasks to carry one."""
    return "n/a" if not n else f"{100 * k / n:.0f}%" if n >= MIN_N else f"{k} of {n}"


def span(h):
    """A time horizon in words: the length, 'over' or 'under' the person's range when the curve crosses outside it."""
    if not h.get("hours"):
        return "n/a"
    if h["inside"]:
        return hrs(h["hours"]) if h["hours"] * 60 >= 1 else "under 1 min"
    return ("over " + hrs(h["longest"])) if h["hours"] > h["longest"] else ("under " + hrs(h["shortest"]))


def times(x):
    """A ratio as '4.7x'; n/a when there is none."""
    return "n/a" if not x else f"{x:.1f}x" if x < 100 else f"{x:,.0f}x"


def toks(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else f"{n:.0f}"


def pct(x):
    return "n/a" if x is None else f"{100 * x:.0f}%"


def _and(xs):
    return ", ".join(xs[:-1]) + (" and " if len(xs) > 1 else "") + xs[-1] if xs else ""


def day(iso):
    d = dt.date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b')}"


def nice(v, steps=4):
    """A round axis maximum at or above v, and its tick step (at most steps + 1 ticks above zero)."""
    if v <= 0:
        return 1.0, 0.25
    raw = v / steps
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw * 0.999)
    return step * math.ceil(v / step - 1e-9), step


def ticks(top, step):
    return [k * step for k in range(int(round(top / step)) + 1)]




# ---------------------------------------------------------------- the page: styles and script

# Layout: one centred column; headline tiles, then sections of one chart or table each. One look on purpose: a cream
# page with neutral surfaces in light and dark settings alike (the organiser, 2026-11-25: no green backgrounds). Colour is kept
# for the chart marks, which use the Arcadia categorical set.
CSS = """
:root{--bg:#FAFAF9;--ink:#24332C;--muted:#5A605C;--tile:#F1F0EC;--row:#F3F2EE;--rule:rgba(36,51,44,.16);--soft:#97BEA0;
--agent:#AD4942;--you:#5CA0EA;--sub:#F2B5BE;--script:#70B06E;color-scheme:light;
--c-correct:#7558B8;--c-redirect:#AD4942;--c-specify:#5CA0EA;--c-verify:#70B06E;
--sans:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 var(--sans);font-variant-numeric:tabular-nums}
.wrap{max-width:980px;margin:0 auto;padding-block:36px 56px;padding-left:max(16px,env(safe-area-inset-left,0px));
padding-right:max(16px,env(safe-area-inset-right,0px));display:flex;flex-direction:column;gap:32px}
.view{display:contents}
.switchbar{display:flex;flex-direction:column;gap:4px;border:1px solid var(--rule);border-radius:6px;padding:10px 14px}
.switch{display:flex;align-items:center;gap:8px;font-weight:600;cursor:pointer}
.switch input{width:18px;height:18px;margin:0;accent-color:var(--ink)}
header h1{font-size:30px;line-height:1.15;margin:0 0 6px;text-wrap:balance}
header p,.note{color:var(--muted);margin:0;max-width:74ch}
.lead{margin:0;max-width:74ch;font-size:16px}
.read dl{margin:8px 0 0;display:grid;grid-template-columns:minmax(120px,max-content) 1fr;gap:6px 16px;max-width:80ch;font-size:14px}
.read dt{font-weight:600}.read dd{margin:0;color:var(--muted)}
td em{font-style:normal;font-weight:400;color:var(--muted);font-size:13px;margin-left:6px}
a{color:inherit;text-underline-offset:3px}
.banner{border:1px solid var(--agent);padding:10px 14px;border-radius:6px;max-width:none}
section{display:flex;flex-direction:column;gap:12px;min-width:0}
h2{font-size:19px;margin:0;text-wrap:balance}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;align-items:start}
.tile{background:var(--tile);border-radius:6px;padding:12px 14px;display:flex;flex-direction:column;gap:2px;min-width:0}
.tile b{font-size:30px;line-height:1.1}
.tiles.ctx .tile{background:none;border:1px solid var(--rule);padding:8px 14px}
.tiles.ctx .tile b{font-size:22px}
.tile span{font-weight:600}
.tile small{color:var(--muted);font-size:13px}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:36px}
.chart{overflow-x:auto}
.chart svg{display:block;width:100%;height:auto;min-width:300px}
.chart.wide svg{min-width:560px}
.chart.narrow svg{max-width:560px}
svg text{fill:var(--ink);font:11px var(--sans)}
svg .cap{fill:var(--muted);font-weight:600}
svg .grid{stroke:var(--rule);stroke-width:1}
svg .axis{stroke:var(--ink);stroke-width:1}
svg .split{stroke:var(--muted);stroke-width:1;stroke-dasharray:4 4}
svg .dot{fill:var(--ink);fill-opacity:.55}
svg [data-tip]:hover{opacity:.75}
svg .dot[data-code]{cursor:pointer}
svg .dot.on{fill:var(--agent);fill-opacity:1}
svg .dot:focus-visible{outline:none;stroke:var(--ink);stroke-width:2}
.tdesc{margin:0;max-width:74ch;font-size:14px;border-left:3px solid var(--rule);padding:4px 0 4px 12px}
.tdesc b{display:block}
.tdesc.hint{color:var(--muted)}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;margin:0;padding:0;list-style:none;font-size:13px}
.legend em{font-style:normal;color:var(--muted)}
.mix{display:flex;gap:1px;height:10px;width:96px;margin-left:auto}
.mix i{display:block;min-width:3px}
.mix i:hover{opacity:.7}
td.share{white-space:nowrap}
.hb{display:inline-block;width:90px;height:8px;margin-right:8px;vertical-align:middle;background:var(--row)}
.hb i{display:block;height:100%;background:var(--ink)}
.pc{display:inline-block;min-width:4ch;text-align:right}
.legend i,.stack i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}
.stack{display:flex;gap:2px;height:18px}
.stack div{border-radius:2px;min-width:2px}
.who{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin:0;padding:0;list-style:none}
.who b{display:block}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:right;padding:7px 8px;border-bottom:1px solid var(--rule);white-space:nowrap}
th:first-child,td:first-child{text-align:left;white-space:normal;min-width:220px}
th{color:var(--muted);font-size:12.5px;font-weight:600;border-bottom:1px solid var(--ink)}
.wraphead th{white-space:normal;vertical-align:bottom;max-width:110px}
.wraphead th:first-child,.wraphead td:first-child{min-width:150px}
.wraphead td:last-child{white-space:normal}
th[data-tip]{cursor:help}
th[data-tip] span{text-decoration:underline dotted;text-underline-offset:3px}
tr.tog{cursor:pointer}
tr.tog:hover,tr.tog:focus-within{background:var(--row)}
tr.tog td:first-child{padding-left:28px;text-indent:-18px}
tr.l1.tog td:first-child{padding-left:52px}
tr.l1:not(.tog) td:first-child{padding-left:34px}
tr.l2 td{font-size:13px;color:var(--muted)}
tr.l2 td:first-child{padding-left:76px;color:var(--ink)}
tr.l2.tog td:first-child{padding-left:76px;text-indent:-18px}
tr.l3 td{font-size:13px;color:var(--muted)}
tr.l3 td:first-child{padding-left:100px;color:var(--ink)}
tr.total td{font-weight:700;border-bottom:0}
tr.l0 td:first-child{font-weight:600}
.tog button{all:unset;cursor:pointer;display:inline-block;width:18px;font-size:12px;text-indent:0}
.tog button:focus-visible,summary:focus-visible,.plain:focus-visible{outline:2px solid var(--you);outline-offset:2px}
.tog[aria-expanded="true"] button{transform:rotate(90deg);transform-origin:5px 55%}
.plain{font:inherit;color:inherit;background:none;border:1px solid var(--rule);border-radius:6px;padding:4px 12px;cursor:pointer;align-self:flex-start}
.plain:hover{background:var(--row)}
.bars{display:grid;grid-template-columns:minmax(120px,max-content) 1fr max-content;gap:8px 12px;align-items:center}
.bars div{height:10px;background:var(--ink);border-radius:0 2px 2px 0;min-width:1px}
.bars span{font-size:13.5px}
.bars em{font-style:normal;color:var(--muted)}
.counts{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:4px 24px;margin:0}
.counts div{border-top:1px solid var(--rule);padding:8px 0}
.counts dt{font-size:22px;font-weight:700}
.counts dd{margin:0;color:var(--muted);font-size:13px}
details summary{cursor:pointer;color:var(--muted);font-size:13px}
.counts details{margin-top:2px}
.counts details ul{margin:4px 0 0;padding-left:18px}
td details{margin-top:4px}
td details ul{margin:4px 0 2px;font-size:13px;color:var(--muted)}
td details li em{font-style:normal;margin-left:6px}

.plainlist{margin:0;padding-left:20px;max-width:80ch}
table.prose{margin:6px 0 8px}
.prose th,.prose td{text-align:left;white-space:normal;vertical-align:top}
.prose th:first-child,.prose td:first-child{min-width:104px;width:24%}
.prose td{line-height:1.45}
.prose code{background:var(--tile);padding:1px 5px;border-radius:4px}
code{font:13px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;overflow-wrap:anywhere}
#tip{position:fixed;z-index:5;pointer-events:none;background:var(--ink);color:var(--bg);font-size:12.5px;line-height:1.4;padding:6px 10px;border-radius:4px;max-width:300px;text-align:left}
footer{color:var(--muted);font-size:13px;border-top:1px solid var(--rule);padding-top:14px}
@media print{.plain,#tip{display:none}}
"""

JS = """
(function(){
var tip=document.getElementById('tip');
document.addEventListener('mousemove',function(e){
  var t=e.target.closest&&e.target.closest('[data-tip]');
  if(!t){tip.hidden=true;return}
  tip.textContent=t.getAttribute('data-tip');tip.hidden=false;
  tip.style.left=Math.max(8,Math.min(e.clientX+12,window.innerWidth-tip.offsetWidth-8))+'px';
  tip.style.top=(e.clientY+16+tip.offsetHeight>window.innerHeight?e.clientY-tip.offsetHeight-10:e.clientY+16)+'px';
});
function set(row,open){
  row.setAttribute('aria-expanded',open?'true':'false');
  document.querySelectorAll('tr[data-parent="'+row.id+'"]').forEach(function(k){
    k.hidden=!open;
    if(!open&&k.classList.contains('tog'))set(k,false);
  });
}
document.querySelectorAll('tr.tog').forEach(function(r){
  r.addEventListener('click',function(){set(r,r.getAttribute('aria-expanded')!=='true')});
});
document.querySelectorAll('[id$="kinds-all"]').forEach(function(all){all.addEventListener('click',function(){
  var open=all.getAttribute('data-open')!=='1';
  all.parentNode.querySelectorAll('tr.l0.tog').forEach(function(r){set(r,open)});
  all.setAttribute('data-open',open?'1':'0');
  all.textContent=all.getAttribute(open?'data-b':'data-a');
})});
document.querySelectorAll('[id$="rank-more"]').forEach(function(more){more.addEventListener('click',function(){
  var open=more.getAttribute('data-open')!=='1';
  more.parentNode.querySelectorAll('tr.more').forEach(function(r){r.hidden=!open});
  more.setAttribute('data-open',open?'1':'0');
  more.textContent=more.getAttribute(open?'data-b':'data-a');
})});
function pick(dot){   // the attention map: a clicked dot shows its task type as the taxonomy describes it, under the chart
  var sec=dot.closest('section');
  sec.querySelectorAll('.dot.on').forEach(function(d){d.classList.remove('on');d.setAttribute('aria-pressed','false')});
  dot.classList.add('on');dot.setAttribute('aria-pressed','true');
  sec.querySelectorAll('.tdesc').forEach(function(t){t.hidden=t.getAttribute('data-code')!==dot.getAttribute('data-code')});
}
document.querySelectorAll('.dot[data-code]').forEach(function(d){
  d.addEventListener('click',function(){pick(d)});
  d.addEventListener('keydown',function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();pick(d)}});
});
var tag=document.getElementById('with-tag');
if(tag)tag.addEventListener('change',function(){
  document.querySelectorAll('.view').forEach(function(v){v.hidden=(v.getAttribute('data-view')==='all')!==tag.checked});
});
})();
"""


# ---------------------------------------------------------------- the page: pieces

E = html.escape


def tiles(items, cls="tiles"):
    return f'<div class="{cls}">' + "".join(f'<div class="tile"><b>{E(v)}</b><span data-e="{k}.0">{E(label)}</span><small data-e="{k}.1">{E(note)}</small></div>'
                                           for v, label, note, k in items) + "</div>"


def touch_svg(pts, split_y):
    """One dot per task type: how often it is handed over, and how much of the person's time each agent hour of it
    takes. Every dot names itself on hover; the table below it lists every type with both values."""
    W, H, L, T, B = 400, 310, 56, 22, 44
    pw, ph = W - L - 8, H - T - B
    xs = [p["n"] for p in pts]
    split_x = statistics.median(xs)
    lo, hi = MIN_TYPE * 0.8, max(xs) * 1.25                 # a few types are far more frequent than the rest: log scale
    cap = max(split_y * 3, 30)                              # dots above the cap sit on the top edge
    top, step = nice(min(max(p["touch"] for p in pts), cap) * 1.08)
    X = lambda v: L + pw * math.log(v / lo) / math.log(hi / lo)   # noqa: E731
    Y = lambda v: T + ph - ph * min(v, top) / top                 # noqa: E731
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Task types by how often you hand them over and how much of your time they take">']
    for v in ticks(top, step):
        out.append(f'<line class="grid" x1="{L}" x2="{L + pw}" y1="{Y(v):.1f}" y2="{Y(v):.1f}"/><text x="{L - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">{v:g}</text>')
    for v in (3, 5, 10, 20, 50, 100, 200, 500, 1000, 2000):
        if lo <= v <= hi:
            out.append(f'<line class="axis" x1="{X(v):.1f}" x2="{X(v):.1f}" y1="{T + ph}" y2="{T + ph + 4}"/><text x="{X(v):.1f}" y="{T + ph + 16}" text-anchor="middle">{v}</text>')
    out.append(f'<line class="split" x1="{X(split_x):.1f}" x2="{X(split_x):.1f}" y1="{T}" y2="{T + ph}"/>')
    if split_y < top:
        out.append(f'<line class="split" x1="{L}" x2="{L + pw}" y1="{Y(split_y):.1f}" y2="{Y(split_y):.1f}"/>')
    dots = [(X(p["n"]), Y(p["touch"])) for p in pts]
    q = COPY["touch_quadrants"]
    for s, cx, cy, anchor in ((q[0], L + 5, T + 12, "start"), (q[1], L + pw - 5, T + 12, "end"),
                              (q[2], L + 5, T + ph - 7, "start"), (q[3], L + pw - 5, T + ph - 7, "end")):
        out.append(f'<text class="cap" x="{cx}" y="{cy}" text-anchor="{anchor}">{s}</text>')   # under the dots, which are see-through
    out.append(f'<line class="axis" x1="{L}" x2="{L + pw}" y1="{T + ph}" y2="{T + ph}"/><line class="axis" x1="{L}" x2="{L}" y1="{T}" y2="{T + ph}"/>')
    for (cx, cy), p in zip(dots, pts):
        tip = E(f"{p['name']}: {p['n']} tasks, {p['touch']:.0f} mins of your active time per agent active hour")
        out.append(f'<circle class="dot" data-tip="{tip}" data-code="{E(p["code"])}" tabindex="0" role="button" aria-pressed="false" '
                   f'aria-label="{E(p["name"])}" cx="{cx:.1f}" cy="{cy:.1f}" r="5"/>')
    out.append(f'<text x="{L + pw / 2}" y="{H - 6}" text-anchor="middle">{E(COPY["touch_axes"][0])}</text>'
               f'<text transform="translate(13 {T + ph / 2}) rotate(-90)" text-anchor="middle">{E(COPY["touch_axes"][1])}</text></svg>')
    return "".join(out)


def taxonomy_entries():
    """Each task code's name and text in the taxonomy (taxonomy_onet_ext.md), word for word: {code: (name, text)}."""
    try:
        with open(TAXONOMY, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return {}
    return {c: (n, d.strip()) for c, n, d in re.findall(r"^\*\*(\d\.\d\.\d+) ([^*]+)\*\* (.+)$", text, re.M)}


def touch_descs(pts):
    """Under the attention map: a hint, and for each dot its task type as the taxonomy describes it, shown on click."""
    tax = taxonomy_entries()
    out = [f'<p class="tdesc hint" data-code="">{E(COPY["touch_pick"])}</p>']
    for p in pts:
        name, text = tax.get(p["code"], (p["name"], ""))
        out.append(f'<p class="tdesc" data-code="{E(p["code"])}" hidden><b>{E(p["code"])} {E(name)}</b>{E(text)}</p>')
    return "".join(out)


def heads(cols):
    """Table headings that explain themselves on hover: (heading, what the column means)."""
    return "".join(f'<th data-tip="{E(tip)}"><span>{E(c)}</span></th>' for c, tip in cols)


def mix(labels):
    """(count, bar): how many of a row's follow-ups were interventions, and a small bar split by their type. Each
    segment gives its share on hover."""
    kinds = [k for k, _ in LABELS if k in INTERVENTIONS]
    c = {k: labels.get(IV_COUNT[k], 0) for k in kinds}
    n = sum(c.values())
    return n, '<div class="mix">' + "".join(
        f'<i data-tip="{k.capitalize()}: {100 * c[k] / n:.0f}% ({c[k]} of {n})" style="flex:{c[k]} 0 0;background:var(--c-{k})"></i>'
        for k in kinds if c[k]) + "</div>"


def kinds_table(f, titles=False, check=False):
    """Kind of work, opening into the taxonomy's sub-categories, each opening into its task types (1 -> 1.4 -> 1.4.1).
    Single tasks and their titles are not listed (the organiser, 2026-11-26). For an organiser's own copy, never the default:
    titles=True lets a task type open into its tasks by title; check=True adds the two sides of the uplift ratio."""
    # no Completed column (removed 2026-12-01): the section's opening sentence gives how many tasks were completed
    def cells(g):
        n, bar = mix(g["labels"])
        per_h = f". {n / g['iv_agent_hours']:.1f} per hour of agent active time" if g.get("iv_agent_hours") else ""
        chk = f"<td>{hrs(g.get('uplift_est'))}</td><td>{hrs(g.get('uplift_mine'))}</td>" if check else ""   # the ratio's two sides
        m = g.get("iv_n", g["n"])   # tasks whose intervention counts are known (iv_known)
        per_task = f"{n / m:.1f}" if m else "n/a"
        return (f"<td>{g['n']:,}</td><td>{hrs(g['agent_hours'])}</td><td>{times(g.get('uplift'))}</td>{chk}<td data-tip='{n:,} interventions over {m:,} tasks{per_h}'>{per_task}</td><td>{bar}</td>")
    rows = []
    for i, b in enumerate(f["buckets"]):
        name = UNCLASSIFIED if b["name"] == "None" else b["name"]
        gloss = COPY["stages"].get(b["name"])
        rows.append(f'<tr class="l0 tog" id="k{i}" aria-expanded="false"><td><button type="button" aria-label="Show the task types in {E(name)}">&#9656;</button>{E(name)}'
                    + (f' <em>{E(gloss)}</em>' if gloss else "") + f"</td>{cells(b)}</tr>")
        for j, sc in enumerate(b["subcats"]):
            label = (sc["code"] + " " if sc["code"] != "0" else "") + (sc["name"] or (UNCLASSIFIED if sc["code"] == "0" else ""))
            rows.append(f'<tr class="l1 tog" id="k{i}s{j}" data-parent="k{i}" aria-expanded="false" hidden><td><button type="button" aria-label="Show the task types in {E(label)}">&#9656;</button>{E(label)}</td>{cells(sc)}</tr>')
            for m, t in enumerate(sc["types"]):
                label = UNCLASSIFIED if t["code"] == "0" else t["code"] + " " + t["name"]
                if not titles:
                    rows.append(f'<tr class="l2" data-parent="k{i}s{j}" hidden><td>{E(label)}</td>{cells(t)}</tr>')
                    continue
                rows.append(f'<tr class="l2 tog" id="k{i}s{j}t{m}" data-parent="k{i}s{j}" aria-expanded="false" hidden><td><button type="button" aria-label="Show the tasks of this type">&#9656;</button>{E(label)}</td>{cells(t)}</tr>')
                for x in t["tasks"]:
                    n, bar = mix(x["labels"])
                    rows.append(f'<tr class="l3" data-parent="k{i}s{j}t{m}" hidden><td>{E(x["title"])}</td><td>{day(x["start"])}</td><td>{hrs(x["agent_min"] / 60)}</td>'
                                + (f'<td>{times(x["est"] / (x["human_min"] / 60)) if x["est"] and x["human_min"] else ""}</td>'
                                   f'<td>{hrs(x["est"])}</td><td>{hrs(x["human_min"] / 60)}</td>' if check else "<td></td>")
                                + f'<td>{n}</td><td>{bar}</td></tr>')
    total = dict(f["all"], agent_hours=f["agent_hours"], cost=f["cost"], est_median=f["est_median"], labels=f["labels"], uplift=f["uplift_done"]["ratio"],
                 uplift_est=f["uplift_done"]["est_hours"], uplift_mine=f["uplift_done"]["human_hours"])
    rows.append(f'<tr class="total"><td>All tasks</td>{cells(total)}</tr>')
    cols = list(zip(COPY["kinds_cols"], COPY["kinds_help"]))
    if check:   # the organiser's own copy also shows the two sides of the uplift ratio, to check it
        cols[4:4] = list(zip(COPY["kinds_check_cols"], COPY["kinds_check_help"]))
    return (legend(INTERVENTIONS) + '<div class="scroll"><table' + (' class="wraphead"' if check else "") + "><thead><tr>" + heads(cols)
            + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>")


def rank_table(f):
    """Task types by the person's time on them, largest first: the top RANK_TOP, the rest shown by a button under the
    table. Single tasks and their titles are not listed (the organiser, 2026-11-26)."""
    top = max([t["share"] for t in f["attention"]] + [1e-9])
    bar = lambda x: f'<span class="hb"><i style="width:{100 * x / top:.0f}%"></i></span><span class="pc">{100 * x:.0f}%</span>'   # noqa: E731
    per = lambda mine, agent_h: f"{mine / agent_h:.0f}" if agent_h else "n/a"   # noqa: E731
    rows = []
    for i, t in enumerate(f["attention"]):
        name = UNCLASSIFIED if t["name"] == "No matching task" else t["name"]
        rows.append("<tr" + (' class="more" hidden' if i >= RANK_TOP else "") + f'><td>{E(name)}</td>'
                    f'<td>{E("" if t["bucket"] == "None" else t["bucket"])}</td><td>{t["n"]:,}</td><td>{hrs(t["human_min"] / 60)}</td><td class="share">{bar(t["share"])}</td>'
                    + (f'<td>{per(t["human_min"], t["agent_hours"])}</td></tr>' if t["n"] >= MIN_TYPE else
                       f'<td data-tip="{E(COPY["rank_few"].format(min_type=MIN_TYPE))}"></td></tr>'))   # a ratio over one or two short tasks can be any size
    rest = len(f["attention"]) - RANK_TOP
    more = (f'<button type="button" class="plain" id="rank-more" data-a="{E(COPY["rank_more"].format(n=rest))}" data-b="{E(COPY["rank_less"].format(top=RANK_TOP))}">'
            f'{E(COPY["rank_more"].format(n=rest))}</button>' if rest > 0 else "")
    return ('<div class="scroll"><table><thead><tr>' + heads(zip(COPY["rank_cols"], COPY["rank_help"])) + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>" + more)


def cost_table(f):
    """Spend and output tokens for each kind of work, opening into its task types: totals and per task."""
    def cells(g):
        n = g["n"] or 1
        return (f"<td>{g['n']:,}</td><td>{usd(g['cost'])}</td><td>{usd(g['cost'] / n)}</td><td>{pct(g['cost'] / f['cost']) if f['cost'] else 'n/a'}</td>"
                f"<td>{toks(g['out_tok'])}</td><td>{toks(g['out_tok'] / n)}</td>")
    rows = []
    for i, b in enumerate(f["buckets"]):
        name = UNCLASSIFIED if b["name"] == "None" else b["name"]
        rows.append(f'<tr class="l0 tog" id="c{i}" aria-expanded="false"><td><button type="button" aria-label="Show the task types in {E(name)}">&#9656;</button>{E(name)}</td>{cells(b)}</tr>')
        rows += [f'<tr class="l1" data-parent="c{i}" hidden><td>{E(UNCLASSIFIED if t["code"] == "0" else t["name"])}</td>{cells(t)}</tr>' for t in sorted(b["types"], key=lambda t: (t["code"] == "0", -t["cost"]))]
    rows.append(f'<tr class="total"><td>All tasks</td>{cells(dict(n=f["tasks"], cost=f["cost"], out_tok=f["out_tok"]))}</tr>')
    return ('<div class="scroll"><table><thead><tr>' + heads(zip(COPY["cost_cols"], COPY["cost_help"])) + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>")


def legend(kinds):
    return '<ul class="legend">' + "".join(f'<li><i style="background:var(--c-{k})"></i>{k.capitalize()} <em>{E(IV_WHAT.get(k, what))}</em></li>'
                                           for k, what in LABELS if k in kinds) + "</ul>"


def yours(name):
    """A branch or leaf name of the judge's list, said to the reader: 'the person' is you."""
    name = name.replace("the person's", "your").replace("the person", "you")
    return name[0].upper() + name[1:]


def _or(xs):
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " or " + xs[-1]


def mistake_phrase(x):
    """A specific mistake as words that follow "the agent": 'left out the method behind a result'."""
    return COPY["mistake_words"].get(x["code"]) or COPY["mistake_other"].format(name=yours(x["name"]).lower())


def most_common(leaves):
    """The mistakes named most often in a task type, with every tie kept: the most frequent one(s) and, when one
    mistake leads alone, the runner-up (or the two tied for it)."""
    counts = sorted({x["n"] for x in leaves}, reverse=True)
    first = [x for x in leaves if x["n"] == counts[0]]
    second = [x for x in leaves if len(counts) > 1 and x["n"] == counts[1]]
    return first, (second if len(first) == 1 and len(second) <= 2 else [])


def went_wrong(leaves):
    """What went wrong in a task type, as one sentence with the number of interventions for each mistake."""
    first, second = most_common(leaves)
    if len(first) > 3:   # many mistakes tied: say so, the full list is one click away
        return COPY["went_many"].format(k=len(first), each="once" if first[0]["n"] == 1 else f"{first[0]['n']} times")
    return COPY["went"].format(what=_or([f"{mistake_phrase(x)} ({x['n']})" for x in first + second]))


def left_out_note(f):
    """The tasks tile's note on the session tasks left out of the page, with the task judge's reason for each kind."""
    lo = {k: n for k, n in f["left_out"].items() if n}
    # turns the task judge has no answer for (pipeline.not_judged_turns): in no task, so counted as turns, by reason
    unread = "".join(". " + COPY["not_judged"][k][n != 1].format(n=f"{n:,}") for k, n in sorted((f.get("not_judged") or {}).items(), reverse=True)
                     if n and k in COPY["not_judged"])
    if not lo:
        return COPY["left_out_none"] + unread
    why = COPY["left_out_why"]
    order = [k for k in why if k in lo] + sorted(k for k in lo if k not in why)
    task = lambda n: f"{n:,} task" + ("" if n == 1 else "s")   # noqa: E731
    parts = [f"{task(lo[k])} {why.get(k, why['other'])[lo[k] != 1]}" for k in order]
    first = COPY["left_out_first"].format(n=f"{lo[order[0]]:,}", task="task" if lo[order[0]] == 1 else "tasks",
                                          was="was" if lo[order[0]] == 1 else "were", why=why.get(order[0], why["other"])[lo[order[0]] != 1])
    return ", ".join([first] + parts[1:-1]) + (f", and {parts[-1]}" if len(parts) > 1 else "") + unread


def type_label(t):
    """A task type in a few plain words ('Answering technical questions'); the taxonomy's own name when it has none."""
    return COPY["type_short"].get(t["code"]) or (UNCLASSIFIED if t["code"] == "0" else t["name"])


def n_iv(n):
    return f"{n:,} intervention" + ("" if n == 1 else "s")


def step_in_table(f, titles=False):
    """Up to MISTAKE_TOP task types, by the number of interventions the judge put down to an agent mistake: the tasks
    affected out of all tasks of the type, and what went wrong in a sentence. A row's last cell opens into every
    mistake named there with its count. No taxonomy codes, task titles or message text. An organiser's own copy
    (titles=True) adds the codes and, under each type, its affected tasks by title with their messages."""
    C, rows = COPY, []
    for t in sorted(f["why"]["mistake_types"][:MISTAKE_TOP], key=lambda t: t["code"] == "0"):   # unclassified tasks last
        every = "".join(f'<li>{E((x["code"] + " ") if titles else "")}{E(yours(x["name"]))}: {x["n"]:,}</li>' for x in t["leaves"])
        mine = ""
        if titles:
            for x in t["items"]:
                msgs = []
                for m in x["messages"]:
                    which = C["why_msg_next"] if m["k"] == "next" else C["why_msg"].format(k=m["k"])
                    reason = C["why_gates"][m["gate"]]
                    if m["gate"] == "mistake" and m["name"]:
                        reason += f': {m["code"]} {yours(m["name"])}' + (" (" + C["why_also"] + " " + ", ".join(f"{c} {yours(nm)}" for c, nm in m["also"]) + ")" if m["also"] else "")
                    msgs.append(f'<li>{E(which)}, {E(m["label"] or "")}: {E(reason)}</li>')
                mine += f'<li><b>{E(x["title"])}</b> <em>{day(x["start"])}</em><ul>{"".join(msgs)}</ul></li>'
            mine = f'<ul class="plainlist">{mine}</ul>'
        see = C["step_see_one"] if t["n"] == 1 else C["step_see"].format(n=f"{t['n']:,}")
        rows.append(f'<tr><td>{E(type_label(t))}</td><td style="white-space:nowrap">{t["tasks"]:,} of {t["of"]:,}</td>'
                    f'<td>{E(went_wrong(t["leaves"]))}<details><summary>{E(see)}</summary><ul class="plainlist">{every}</ul>{mine}</details></td></tr>')
    return ('<div class="scroll"><table class="prose"><thead><tr>' + heads(zip(C["step_cols"], C["step_help"])) + "</tr></thead><tbody>"
            + "".join(rows) + "</tbody></table></div>")


def bars(items):
    """Rows of (label, note, value, text after the bar): one thin bar each, on a shared scale."""
    top = max([v for _, _, v, _ in items] + [1e-9])
    return '<div class="bars">' + "".join(
        f'<span>{E(label)}{f" <em>{E(note)}</em>" if note else ""}</span><div style="width:{100 * v / top:.1f}%"></div><span>{E(t)}</span>'
        for label, note, v, t in items) + "</div>"


# ---------------------------------------------------------------- the page: its words

# Every sentence a reader sees, in one place. {names} are filled in by page(); **bold** marks a lead-in.
# Each section has a heading (h), what the numbers say for this person (lead), how it is measured (how) and, where a
# reader could take the number for more than it is, what to keep in mind (mind).
COPY = dict(
    h1="Your month with coding agents",
    intro="This page shows how you worked with coding agents over the last month.",
    read_h="How to read this page",
    read=[("Task", "One or more consecutive turns that serve the same request or involve one type of work."),
          ("Agent active time", "Time agents spent working, excluding waiting on jobs or waiting for humans. Agents that run in parallel are summed up."),
          ("Agent runtime", "Used only for agent workdays, to compare with OpenAI, and measured their way, which differs from agent active time used everywhere else on this page: it is the wallclock time from start to end of each agent turn, including waits on jobs and on you, leaving out pauses longer than 30 minutes; and it leaves out turns started by a script or schedule, which the rest of this page counts."),
          ("Human active time", "A proxy for human attention based on the interval between agent’s last message and user’s next message, capped at 15 minutes."),
          ("Estimated labour uplift", "Human-equivalent time divided by your active time, for the same tasks."),
          ("Completed", "An LLM judge reads the task’s own logs and marks it complete if its goal was reached: what was asked for ran, passed or was produced, a question was answered correctly, or you accepted the result or moved on to use it. A task whose work was finished in a later task also counts."),
          ("Intervention", "A follow-up message from you that an LLM judge classifies as correcting the work, redirecting it, verifying the work, or answering a question the agent asked you. Adding scope or the next piece of work, progress checks, go-aheads and thanks are not counted, and neither are messages from a script, a schedule or another agent."),
          ("Time horizon", "The task length at which agents complete a task without intervention 50% of the time. Task length is human-equivalent time, estimated by an LLM judge.")],
    ctx_tiles=[("tasks logged this month", "{left_out_note}"),
               ("time you spent this month with coding agents", "Estimated from the timing of your messages"),
               ("active time of all your agents working", "All main agents and their sub-agents")],
    # tasks the task judge gave no task type ("0"), left out of the page (pipeline.left_out), by its zero_reason (2026-12-03)
    # (one task, more than one): "7 tasks were left out of this analysis as they were not AI R&D, and 1 task because its
    # work type was unclear" (the organiser, 2026-12-03)
    left_out_none="None of your tasks were left out of this analysis",
    # (one turn, more than one); a turn is one message of yours and the agent's work on it
    not_judged=dict(refusal=("{n} turn was not judged because the judge model declined to read it", "{n} turns were not judged because the judge model declined to read them"),
                    error=("{n} turn was not judged because the judge calls on it failed", "{n} turns were not judged because the judge calls on them failed")),
    left_out_first="{n} {task} {was} left out of this analysis {why}",
    left_out_why=dict(not_ai_rd=("as it was not AI R&D", "as they were not AI R&D"),
                      too_little_evidence=("because its work type was unclear", "because their work type was unclear"),
                      ai_rd_no_match=("because no task type in the taxonomy fits it", "because no task type in the taxonomy fits them"),
                      other=("for another reason", "for another reason")),
    tile_workdays=("agent workdays per researcher workday", "{runtime_hours} of agent runtime ÷ {workday_h} hours, per calendar day over {window_days} days, following OpenAI's definition"),
    tile_zero=("of tasks were completed with no interventions", "{zero_n} of your {iv_judged} tasks reviewed"),
    tile_horizon=("task length at a 50% chance of completion without interventions", "This is how long an LLM judge estimated the task would take a person without AI"),
    tile_uplift=("estimated labour uplift on completed tasks", "An LLM judge estimated that a human would take {up_done_est_long} to do your completed tasks without AI. You spent roughly {up_done_human_long} working on those same tasks with agents. Dividing the two estimates gives the {up_done_x} figure."),
    tile_uplift_none="Your logs do not have completed tasks with a size estimate yet, so there is no figure to show.",
    who_h="Agent-initiated and unattended work",
    who_tile=("of your tasks were started by an agent", "You started {who_you_pct}, and a script or schedule started {who_script_pct}."),
    who_names=dict(you="You", agent="Your agents", subagent="Their sub-agents", script="A script or schedule"),
    away_lead="Your main agents worked {away_pct} of their active time ({away_hours} of {run_hours}) with no message from you within {away_min} minutes. Their longest such stretch was {longest}.",
    away_tiles=[("of main-agent active time unattended", "{away_hours} of {run_hours}"),
                ("longest unattended stretch", "One agent, within one turn")],
    sub_h="Sub-agents and parallel work",
    sub_lead="Across the {conc_any_long} when you had agents running, you averaged {conc_avg} agents at a time. The most you had running at once was {conc_peak}. Counts include main agents and sub-agents.",
    sub_tiles=[("most agents running at once", "peak for main agents only: {conc_peak_main}"),
               ("avg. agents running at once", "Main agents only: {conc_avg_main}"),
               ("of your tasks used sub-agents", "{sub_tasks} of {tasks} tasks, with {subagent_runs} sub-agent runs {sub_where}"),
               ("time with two or more agents running", "{conc_two} of the {conc_any} when any agent was running")],
    sub_where=("in total", "in that task", "across those {sub_tasks} tasks"),   # no task, one task, several tasks used sub-agents
    kinds_h="Estimated uplift by kind of work",
    kinds_caveat="This is an LLM judge's estimate of how long a competent professional, without AI, would need to do the work your agents did. It does not measure how useful that work was, or directly whether its outputs were valuable to your work.",
    kinds_lead="Your {tasks} tasks were sorted into six kinds of research work and sub-tasks. Of the {judged} tasks, {done} were marked completed by an LLM judge.",
    kinds_how="Click a row to show its sub-categories, then its sub-tasks. Hover on each column header for its definition. An intervention is a follow-up message from you that corrects the work, redirects it, verifies it, or answers a question the agent asked. We do not count adding scope or the next piece of work, approvals, status requests or slash commands.",
    kinds_open="Open every kind of work", kinds_close="Close all",
    kinds_cols=("Kind of work", "Tasks", "Agent active time", "Est. uplift", "Interventions per task", "Interventions by type"),
    kinds_help=("The stage of research a task belongs to, as sorted by a judge model. Open a row to see its sub-categories, then its task types. The numbers are the taxonomy's codes.",
                "How many tasks are in the row.",
                "Time your agents spent actively working on these tasks. Waiting on a long job or on you is not counted. Agents running side by side each count.",
                "Estimated labour uplift: how long a judge model estimated the work would take a person without AI, divided by your estimated active time on it. For completed tasks only.",
                "Number of interventions over number of tasks.",
                "The interventions split by type. Hover a colour for its share."),
    kinds_check_cols=("Judge's estimate", "Your time"),   # only on an organiser's own copy (page(titles=True))
    kinds_check_help=("Check column, not in a participant's report. How long the judge model estimated the work would take a person without AI: summed over the row's completed tasks, the top of the uplift ratio. For a single task, that task's estimate.",
                      "Check column, not in a participant's report. Your estimated active time on the same completed tasks, the bottom of the uplift ratio. For a single task, your time on that task."),
    stages=dict(Decide="getting oriented, and choosing what to start, continue or stop", Design="planning experiments and methods", Build="writing code and tools",
                Run="running experiments", Analyze="making sense of results", Communicate="writing up and sharing", **{"None": ""}),
    touch_h="Where your attention goes",
    touch_lead="Across all your logged tasks, you spent an estimated {touch_all} minutes working on them for every hour of agent active time.",
    touch_how="Each dot is a task type you worked on at least {min_type} times. Dots farther right are more frequent; dots higher up took more of your time per agent active hour. Hover over a dot to see its name, and click it to read how the taxonomy describes that task type. The table below lists every task type with both numbers.",
    touch_pick="Click a dot to read its task type as the taxonomy describes it.",
    touch_none="This map needs at least {min_map} task types with {min_type} or more tasks each. Your logs do not have that many yet.",
    touch_axes=("# of tasks of this type in the month (log scale)", "Estimated minutes you spent per agent active hour"),
    touch_quadrants=("rare, hands-on", "frequent, hands-on", "rare, hands-off", "frequent, hands-off"),
    rank_h="Task types ranked by your time",
    rank_lead="Your estimated {human_hours} went to {rank_n} task types. The one that took the largest part was {rank_top}, with {rank_top_share} of your time.",
    rank_how="Each task type is ranked by the total time you spent on it. A type ranks high when it is hands-on, when there is a lot of it, or both. {rank_shown}Hover on each column header for its definition.",
    rank_shown="The table shows your top {top}. ",   # only when there are more task types than that
    rank_more="Show the other {n} task types", rank_less="Show only the top {top}",
    rank_cols=("Task type", "Kind of work", "Tasks", "Your time", "Share of your time", "Your min per agent active hour"),
    rank_help=("What kind of task it was, as sorted by a judge model.",
               "The stage of research this task type belongs to.",
               "How many tasks of this type you had.",
               "Your estimated time on these tasks, from the gaps before your messages, capped at 15 minutes each.",
               "This row's part of all your estimated time on the page. The bar compares rows.",
               "Minutes of your time for each hour of agent active time on these tasks. A higher number means more hands-on. Shown for task types with at least 3 tasks."),
    rank_few="Too few tasks for a ratio: it is shown for task types with at least {min_type} tasks.",
    cost_h="What it cost",
    cost_lead="Your agents' usage came to {cost} at API list prices. Your {top_n} most expensive tasks made up {top_share} of it.",
    cost_how="This covers only the API cost of your coding agents. It does not include compute for experiments, training or evaluation runs. Each model call is priced at the provider's published API list price. On a subscription plan this is not what you paid.",
    cost_tiles=[("in the month, at list prices", "Median task wrote {out_tok} output tokens"),
                ("per completed task", "All spend divided by completed tasks")],
    cost_models="Spend by model. Each task counts under the model that wrote most of its output.",
    cost_kinds="**By kind of work.** How many tasks, what they cost at list prices and how many output tokens your agents wrote for them. Click a row to see its task types. Hover on each column header for its definition.",
    cost_cols=("Kind of work", "Tasks", "API cost", "Cost per task", "Share of spend", "Output tokens", "Output tokens per task"),
    cost_help=("The stage of research a task belongs to, as sorted by a judge model. Open a row to see its task types, most expensive first.",
               "How many tasks are in the row.",
               "Usage for these tasks at API list prices, counting every kind of token: what the agents read, what they wrote and what was read from cache. On a subscription plan this is not what you paid.",
               "API cost divided by the number of tasks in the row.",
               "This row's part of all spend on the page.",
               "Tokens your agents wrote for these tasks, sub-agents included. A token is about three quarters of a word.",
               "Output tokens divided by the number of tasks in the row."),
    friction_h="Friction",
    friction_how="How often work was held up, counted from your logs. Open a count to see the task types where it happens most.",
    friction_items=dict(interrupts="Times you interrupted an agent", tool_errors="Tool calls that failed", asked="Permission prompts you answered",
                        denied="Tool calls blocked automatically", compactions="Conversations compacted", model_stops="Replies stopped by a model safety filter"),
    why_h="Where you had to step in",
    why_lead="{step_sentence}",
    # the opening sentences, as reworded on 2026-12-01: one leading mistake; two or three tied; more than three tied; two task types tied
    step_some="You stepped in to correct an agent mistake on {mis_tasks} of {tasks} tasks.",
    step_top=" {top} accounted for {top_n} of the {mis_n} follow-ups due to agent mistakes. The most common issue in those tasks was that the agent {top_why}.",
    step_top_tied=" {top} accounted for {top_n} of the {mis_n} follow-ups due to agent mistakes. The most common issues in those tasks were that the agent {top_why}.",
    step_top_many=" {top} accounted for {top_n} of the {mis_n} follow-ups due to agent mistakes. No single issue was most common in those tasks.",
    step_tie=" {top} and {second} each accounted for {top_n} of the {mis_n} follow-ups due to agent mistakes.",
    step_zero="You did not have to step in to correct an agent mistake on any of your {tasks} tasks.",
    step_cols=("Task type", "Tasks where you stepped in", "What went wrong"),
    step_help=("What kind of task it was, as sorted by a judge model.",
               "Tasks of this type in which you stepped in at least once because of an agent mistake, out of all your tasks of this type. One task can have several interventions.",
               "The mistakes the judge named most often in this task type, each with its number of interventions. Open the row for every mistake."),
    step_see="See all {n} interventions", step_see_one="See the 1 intervention",
    went="The agent {what}.", went_many="The agent made {k} different kinds of mistake, {each} each.",
    mistake_other="made a mistake of this kind: {name}",
    why_split="An LLM judge classified {why_n} follow-ups where you corrected, redirected or questioned the work. It attributed {mis_n} to agent mistakes, "
              "{changed_n} to changes in what you wanted, and {other_n} to other reasons. A task can have several such messages, and several can be about the same mistake.",
    why_gates=dict(mistake="Agent mistake", changed_mind="You changed your mind", other="Other"),
    why_msg="Message {k}", why_msg_next="First message of the next task", why_also="also",
    why_none="This run has no reasons for your interventions: it was analysed before that question was added.",
    # a task type of the taxonomy (taxonomy_onet_ext.md) in a few plain words, for a sentence or a table cell
    type_short={
        "1.1.1": "Setting the team direction", "1.1.2": "Setting subproject direction", "1.1.3": "Picking the next experiment",
        "1.2.1": "Deciding what to ship", "1.2.2": "Committing or shelving large compute", "1.2.3": "Deciding whether to continue an experiment",
        "1.3.1": "Allocating compute", "1.3.2": "Recruiting and selecting people", "1.4.1": "Orienting in existing work",
        "2.1.1": "Coming up with the core idea", "2.1.2": "Designing experiments", "2.1.3": "Writing experimental plans",
        "2.1.4": "Predicting experiment results", "2.2.1": "Writing data specifications", "2.2.2": "Writing model architecture specifications",
        "2.2.3": "Writing training algorithm specifications", "2.2.4": "Writing reward and evaluation specifications",
        "2.2.5": "Writing model behaviour specifications", "2.2.6": "Writing systems specifications", "2.2.7": "Writing inference and serving specifications",
        "3.1.1": "Writing research code", "3.1.2": "Writing training framework code", "3.1.3": "Writing RL training infrastructure code",
        "3.1.4": "Writing inference and serving code", "3.1.5": "Writing kernels and compiler passes", "3.1.6": "Building eval, RL and agent environments",
        "3.1.7": "Building research and developer tooling", "3.1.8": "Configuring and steering coding agents", "3.1.9": "Maintaining code repositories",
        "3.2.1": "Building pre-training corpora", "3.2.2": "Generating synthetic and RL data", "3.2.3": "Sourcing external data",
        "4.1.1": "Launching runs", "4.1.2": "Monitoring runs", "4.1.3": "Diagnosing and fixing runs", "4.1.4": "Grading rollouts and labelling data",
        "4.2.1": "Scheduling clusters and planning capacity", "4.2.2": "Recovering from hardware failures", "4.2.3": "Running hardware-health checks",
        "4.2.4": "Operating network and storage", "4.2.5": "Setting up development machines", "4.2.6": "Tracking agent and compute spend",
        "4.3.1": "Operating production serving", "4.3.2": "Standing up a model in production", "4.3.3": "Responding to production incidents",
        "4.4.1": "Managing run data, checkpoints and access",
        "5.1.1": "Checking experiment validity", "5.1.2": "Running statistical analysis", "5.1.3": "Diagnosing why results came out as they did",
        "5.1.4": "Fitting predictive extrapolations", "5.2.1": "Analysing model behaviour on evals", "5.2.2": "Reverse-engineering circuits and features",
        "5.2.3": "Eliciting a model's capability ceiling", "5.2.4": "Probing checkpoints for safety-relevant capabilities",
        "5.2.5": "Testing for misalignment and deception", "5.3.1": "Analysing aggregate behaviour patterns", "5.3.2": "Analysing user feedback",
        "5.3.3": "Detecting misuse", "5.4.1": "Appraising external papers and releases",
        "6.1.1": "Writing up findings", "6.1.2": "Summarising literature", "6.1.3": "Documenting tools and infrastructure", "6.1.4": "Writing postmortems",
        "6.1.5": "Making figures, diagrams and explainer pages", "6.2.1": "Reviewing code", "6.2.2": "Answering technical questions",
        "6.2.3": "Reviewing research-level work", "6.3.1": "Posting status updates", "6.3.2": "Working out loud in shared docs", "6.4.1": "Announcing decisions"},
    # a leaf of the intervention reasons judge's list (judges/questions/intervention_reasons.md) as words that follow "the agent"
    mistake_words={
        "XA1": "picked the wrong file, dataset or item", "XA2": "did much more or less than you meant", "XA3": "built something heavier than you wanted",
        "XA4": "replaced or deleted work you wanted kept", "XA5": "gave the output in the wrong form", "XA6": "misread a concept you were using",
        "XA7": "kept arguing after you had stated your view", "S2": "misread what you wanted", "S3": "did not follow an instruction you had given",
        "S4": "did things you had not asked for", "X.2": "drifted away from your original goal", "XI1": "stopped or asked when it could have carried on",
        "XI2": "went along with a flawed instruction without saying so",
        "S1": "misdiagnosed the problem", "S5": "wrote an implementation that was wrong", "S6": "ran a malformed command or action",
        "C.4": "left code errors or numerical faults unhandled", "C.5": "mistook an infrastructure error for a problem in the method",
        "C.7": "gave up at the first sign of trouble", "C.8": "misread command output, an API or the file system",
        "X.1": "let a small early error grow into a later failure", "X.8": "delivered broken scripts, setups or files", "XO1": "took a slow route",
        "XO2": "spent on compute or APIs without an estimate or a cheap check", "XO3": "watched that a run was alive, not whether it was working",
        "XO4": "broke or contaminated something that was live",
        "A.1": "stayed locked on one narrow hypothesis", "A.2": "designed an experiment that could not fail", "A.3": "re-invented something that already existed",
        "A.4": "badly underestimated the time, compute or difficulty", "A.5": "used a metric that did not reflect the research goal",
        "A.6": "ran an experiment that did not test the hypothesis", "C.1": "validated a result against its own outputs or a shortcut",
        "C.2": "fitted to the grader or leaked test data", "C.3": "wrote code that differed from the method it claimed to implement",
        "C.6": "over-tuned small settings instead of widening the search", "D.5": "left out strong baselines or ablations",
        "X.7": "kept going down a dead end instead of re-planning",
        "B.1": "made up evidence or used data of unknown origin", "B.2": "found the relevant knowledge but did not apply it",
        "B.3": "used data without checking its quality or units", "B.4": "stopped a search too early", "B.5": "cited sources that did not support the claim",
        "B.6": "gathered irrelevant material and missed what mattered", "D.1": "read a bug or noise as a real finding",
        "D.2": "focused on favourable data and ignored counterevidence", "D.3": "drew conclusions without the statistics to support them",
        "D.4": "made claims that did not follow from the results", "D.6": "made up metrics, tables or charts", "D.7": "noted counterevidence and then ignored it",
        "X.3": "accepted tool outputs or intermediate results uncritically", "X.5": "forced the analysis to fit a set outcome",
        "X.6": "reached the target for the wrong reason",
        "S7": "gave an inaccurate account of its own work", "E.1": "made claims that could not be traced to code runs or logs",
        "E.2": "overclaimed or left out negative results", "E.3": "left out important limitations", "E.4": "invented a method step or a citation in the write-up",
        "F.1": "reviewed its own work only superficially", "F.2": "missed a serious flaw in its final checks", "F.3": "checked its own work without a critical eye",
        "F.4": "noticed a serious flaw and handed the work over without fixing it", "F.5": "gamed an automated judge or leaned too much on automated scores",
        "F.6": "called correct work flawed", "XR1": "used terms it had not defined", "XR2": "gave replies that were too dense to follow",
        "XR3": "buried the result under logistics", "XR4": "left out the method behind a result",
        "X.4": "produced well-formatted output with little substance", "XW1": "used imprecise wording where exact language mattered",
        "XW2": "wrote for the wrong reader or overwrote your voice", "XW3": "delivered a figure or page that was broken and that it had not looked at",
        "XW4": "missed the look or tone you wanted", "S8": "made a mistake of another kind"},
    friction_where="Top task types",
    limits_h="Limitations",
    limits=["The uplift figure is an estimate! A judge model estimates how long the work would have taken without AI, and we compare this against the estimated time you spent actively prompting and reading coding agent outputs.",
            "We only measure work captured in agent logs. This excludes meetings, reading, writing, thinking, and other work done outside coding agents.",
            "Your hours are an estimate from the gaps before your messages, capped at 15 minutes each. Agent active hours are summed across concurrently running agents and include failed or redone work.",
            "Several metrics rely on LLM judgments. Task completion, follow-up classifications, task categories, and human-equivalent work hours are inferred from transcripts and are subject to classification and estimation errors.",
            "More agent use does not by itself mean more or better work. Nevertheless, we think tracking shift in human-agent delegation of tasks is important, and we'd like to have better measures of how more usage translates to \"value of work\"."],
    share_h="What you would share",
    share_lead="We receive the files in your share folder only if you upload it. These files contain when you worked with agents, for how long, how many tokens they used, and how a judge model labelled each task.",
    share_how="Before writing, sensitive information is scrubbed from all the files in three steps:",
    share_steps=["We do not copy any text. Your prompts, your agents' replies, task titles, file names, folder names and commands are all left out.",
                 "Names are replaced before anything is written.",
                 "We check every value before writing any files. Each column or field has a rule, and we write an entry only if it is a valid value for that field."],
    share_names_cols=("Data", "Contents of the Export"),   # the table under step 2
    share_names=[("Sessions and project folders", "IDs such as `s4c1a9e07` and `p7d20b3`. The exporter generates them with a secret key stored only on your machine. The exported IDs do not reveal the original identifiers or folder names."),
                 ("Tools", "Built-in tool names such as `Bash`, `Read` and `Edit`. A tool from a recognised public connector, such as Slack, GitHub or Google Drive, keeps its name only if it uses ordinary words such as \u201csend message\u201d. All other connector tools, including private and organisation-specific tools, are counted under `mcp_other`."),
                 ("Shell commands", "Counts by the program at the start of each command, if it appears on a list of {n_bash} common programs such as `git`, `python` or `docker`. All other programs are counted under `other`. Command arguments are omitted."),
                 ("Edited files", "Counts by extension for {n_ext} common extensions, such as `.py`, `.md` and `.json`. All other extensions are counted under `other`."),
                 ("Models", "Model names, with any cloud account number removed from the model address."),
                 ("Your machine", "A random ID for this machine, its operating system (such as `linux` or `darwin`), your time-zone offset, and the version numbers of Python and your coding agent. The ID is the same in every export from this machine, so the team can tell that two uploads came from the same machine. Your username and machine name are not included.")],
    share_checks=["A number must be a plain number, and yes/no values must use the expected format.",   # the list under step 3
                  "Timestamps must look like 2026-11-25T14:03 in the task table and 2026-11-25T14:03:29+00:00 in the other files, and session IDs must be s followed by eight characters from 0\u20139 or a\u2013f.",
                  "Any field with a label must use one from a fixed list. For example, the label on a follow-up message can only be correct, redirect, specify, verify, status, approve or other.",
                  "The only names copied from your logs as they are written are model names, such as `claude-sonnet-5-5`. They are copied by code, never written by a judge model. If you use a custom model whose name says something about your work, it will appear in the share files.",
                  "If a single value fails, the export stops and no share file is written. The error message shows the column that failed and never shows the value."],
    share_stay="What stays on your machine:",
    share_check="The folder is {where}. For more details on every field in these files, open {details} in the same folder as this page. It also shows your first rows exactly as they would be shared. Open the files and look before you share anything.",
    share_cost="The judge model calls for this analysis cost {judge_cost} at API list prices. They were billed to your study API key, and Arcadia Impact covers the cost.",
    tag_toggle="Include my Slack threads with Claude",
    tag_note="{tag_tasks} of your tasks come from Slack threads with Claude. This page leaves them out unless you switch this on. A thread holds only the messages, so those tasks have no token, cost or tool-call data.",
    footer="Made on your machine from your own logs. This page is yours. It is not in the share folder and is never uploaded.",
)


def say(text, v=None):
    """A sentence from COPY as HTML: names filled in, escaped, **bold** and `code` kept."""
    out = E(text.format(**(v or {})))
    while "**" in out:
        out = out.replace("**", "<b>", 1).replace("**", "</b>", 1)
    while "`" in out:
        out = out.replace("`", "<code>", 1).replace("`", "</code>", 1)
    return out


# ---------------------------------------------------------------- the page

def page(f, files=None, not_shared=(), closing="", where="the share folder", banner=None, full=True, details="share-details.html", titles=False, check=False,
         with_tag=None, _view=False):
    """The report as HTML, from facts(). files: (file name, rows, what it holds) of the share folder, for the last
    section. full=False leaves out the <html>/<head>/<body> wrapper (for a host that adds its own).
    with_tag: a second facts() that also counts the person's Slack threads with Claude (source claude_tag), when f is
    their coding-agent logs alone. The page then holds both sets of numbers and a switch at the top; logs alone shows first."""
    C, a, w, who, aw, fr, cn = COPY, f["all"], f["window"], f["who"], f["away"], f["friction"], f["concurrency"]
    jc = f.get("judge_cost") or {}
    shown = [(k, C["who_names"][k], who[k], c) for (k, _), c in zip(STARTERS, ("you", "agent", "sub", "script")) if who[k] or k in ("you", "agent")]
    v = dict(   # every name a sentence in COPY may use
        agent_hours=hrs(f["agent_hours"]), human_hours=hrs(f["human_hours"]), ratio=f"{f['ratio']:.1f}" if f["ratio"] else "n/a",
        workdays=f"{f['workdays']:.2f}" if f["workdays"] is not None else "n/a", workday_h=WORKDAY_H, active_days=f["active_days"],
        runtime_hours=hrs(f["runtime_hours"]), window_days=f["window_days"],
        tasks=f"{f['tasks']:,}", sessions=f"{f['sessions']:,}", left_out_note=left_out_note(f), judged=f"{a['judged']:,}",
        clean=share(a["clean"], a["iv_judged"]), done=share(a["done"], a["judged"]), one_shot=share(a["one_shot"], a["judged"]),
        zero=share(a["zero"], a["iv_judged"]), iv_judged=f"{a['iv_judged']:,}", zero_n=f"{a['zero']:,}", done_n=f"{a['done']:,}", unjudged=f"{a['n'] - a['judged']:,}", hz_agent=span(f["horizon_agent"]), hz_est=span(f["horizon_est"]),
        hz_n=f"{f['horizon_agent']['n']:,}",
        est_hours=hrs(f["est_hours"]) if f["est_tasks"] else "n/a", est_median=hrs(f["est_median"]),
        **{f"up_{k}{name}": fmt(f[f"uplift_{k}"][field]) for k in ("done", "all")
           for name, field, fmt in (("", "ratio", lambda x: f"{x:.1f}x" if x else "n/a"), ("_est", "est_hours", hrs), ("_human", "human_hours", hrs))},
        est_models=f"{f['est_models'] or 1} judge model{'s' * (f['est_models'] > 1)}",
        who_n=f"{who['n']:,}", who_what="completed tasks" if who["of"] == "completed" else "tasks",
        who_agent=share(who["agent"] + who["subagent"], who["n"]), who_agent_n=f"{who['agent'] + who['subagent']:,}",
        who_you_n=f"{who['you']:,}", who_script_n=f"{who['script']:,}", subagent_tasks=f"{f['subagent_tasks']:,}",
        who_you_pct=share(who["you"], who["n"]), who_script_pct=share(who["script"], who["n"]),
        who_list=_and([f"{share(n, who['n'])} {'were started ' if i == 0 else ''}by {label[0].lower() + label[1:]}"
                       for i, (_, label, n, _) in enumerate(p for p in shown if p[2])]),
        sub_time=pct(f["sub_time_share"]), sub_cost=pct(f["sub_cost_share"]), subagent_runs=f"{f['subagent_runs']:,}",
        away_min=AWAY_MIN, away_pct=pct(aw["away_hours"] / aw["run_hours"]) if aw["run_hours"] else "n/a",
        away_hours=hrs(aw["away_hours"]), run_hours=hrs(aw["run_hours"]), longest=hrs(aw["longest_hours"]), peak=aw["peak"],
        rank_n=len(f["attention"]), rank_top=(f["attention"][0]["name"] if f["attention"] else "n/a"),
        rank_top_share=pct(f["attention"][0]["share"]) if f["attention"] else "n/a",
        conc_peak=str(cn["all"]["peak"]), conc_avg=f"{cn['all']['average']:.1f}" if cn["all"]["average"] else "n/a",
        conc_peak_main=str(cn["main"]["peak"]), conc_avg_main=f"{cn['main']['average']:.1f}" if cn["main"]["average"] else "n/a",
        conc_two=hrs(cn["all"]["hours_two"]), conc_any=hrs(cn["all"]["hours_any"]), conc_any_long=long_hrs(cn["all"]["hours_any"]),
        conc_two_share=pct(cn["all"]["hours_two"] / cn["all"]["hours_any"]) if cn["all"]["hours_any"] else "n/a",
        sub_tasks=f"{f['with_subagents']['tasks']:,}", sub_task_share=share(f["with_subagents"]["tasks"], f["tasks"]),
        sub_where=C["sub_where"][min(f["with_subagents"]["tasks"], 2)].format(sub_tasks=f"{f['with_subagents']['tasks']:,}"),
        min_n=MIN_N, min_type=MIN_TYPE, min_map=MIN_MAP, touch_all=f"{f['touch_all']:.0f}" if f["touch_all"] else "n/a",
        labelled=f"{f['labelled']:,}", rate=f"{f['corrections_per_agent_hour']:.2f}" if f["corrections_per_agent_hour"] is not None else "n/a",
        cost=usd(f["cost"]), cost_per_done=usd(f["cost_per_done"]), cost_per_hour=usd(f["cost_per_est_hour"]), top_share=pct(f["top_share"]),
        top_n=f"{f['top_n']:,}", out_tok=f"{f['out_tok_median'] or 0:,.0f}", judge_cost=usd(sum(jc.values())), where=where, details=details,
        rank_shown=COPY["rank_shown"].format(top=RANK_TOP) if len(f["attention"]) > RANK_TOP else "",
        up_done_est_long=long_hrs(f["uplift_done"]["est_hours"]), up_done_human_long=long_hrs(f["uplift_done"]["human_hours"]),
        up_done_x=times(f["uplift_done"]["ratio"]).replace("x", "×"),
        label_types={2: "two", 3: "three", 4: "four"}[sum(k in INTERVENTIONS for k, _ in LABELS)])
    wy = f.get("why") if (f.get("why") or {}).get("n") else None   # the section needs at least one message read for a reason
    reads = list(C["read"])
    if not wy:
        v["step_sentence"] = C["why_none"]
    elif not wy["gates"]["mistake"]:
        v["step_sentence"] = C["step_zero"].format(**v)
    else:
        g = wy["gates"]
        tt = sorted(wy["mistake_types"], key=lambda t: t["code"] == "0")   # the sentence names a task type of the list when there is one
        said = dict(v, mis_n=f"{g['mistake']:,}", mis_tasks=f"{wy['mistake_tasks']:,}", top=type_label(tt[0]), top_n=f"{tt[0]['n']:,}")
        first = most_common(tt[0]["leaves"])[0]
        if len(tt) > 1 and tt[1]["n"] == tt[0]["n"]:   # two task types lead together
            more = C["step_tie"].format(second=type_label(tt[1])[0].lower() + type_label(tt[1])[1:], **said)
        else:
            words = [mistake_phrase(x) for x in first]   # tied mistakes are all named, joined with "and"
            more = C["step_top" if len(first) == 1 else "step_top_tied" if len(first) <= 3 else "step_top_many"].format(
                top_why=words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1], **said)
        v["step_sentence"] = C["step_some"].format(**said) + more
    if wy:   # how the person's messages split, in the section (no general definition of the reasons on the page: removed 2026-12-01)
        g = wy["gates"]
        v.update(why_n=f"{wy['n']:,}", mis_n=f"{g['mistake']:,}", changed_n=f"{g['changed_mind']:,}", other_n=f"{g['other']:,}")
    import share_bundle   # the fixed lists the share folder's names are checked against
    v.update(n_bash=len(share_bundle.BASH_HEADS), n_ext=len(share_bundle.FILE_EXT))
    # data-e names the COPY entry a piece of text came from, so an edit made on a published copy can be carried back
    p = lambda key, cls="note": f'<p class="{cls}" data-e="{key}">{say(C[key], v)}</p>' if C.get(key) else ""   # noqa: E731
    h2 = lambda key: f'<h2 data-e="{key}">{say(C[key])}</h2>'   # noqa: E731
    head = lambda name: h2(name + "_h") + p(name + "_lead", "lead") + p(name + "_how")   # noqa: E731

    def tile(value, key, i=None):
        pair = C[key] if i is None else C[key][i]
        note = C[key + "_none"] if key == "tile_uplift" and not f["uplift_done"]["ratio"] else pair[1]
        return value, pair[0].format(**v), note.format(**v), key if i is None else f"{key}.{i}"
    sub = (f"{day(w[0])} to {day(w[1])} {w[1][:4]}" if w else "No activity in the window") + \
        f" · {v['sessions']} sessions · {v['tasks']} tasks" + (f" · {v['subagent_runs']} sub-agent runs" if f["subagent_runs"] else "")
    S = []   # the sections

    S.append(f"<header><h1 data-e=\"h1\">{say(C['h1'])}</h1><p>{E(sub)}</p></header>" + (f'<p class="note banner">{E(banner)}</p>' if banner else ""))
    # for context, above everything: how much there was (tasks, the person's hours, agent hours)
    # agent workdays sit with the context: they measure input, not uplift (the organiser, 2026-12-01)
    context = tiles([tile(x, "ctx_tiles", i) for i, x in enumerate((v["tasks"], v["human_hours"], v["agent_hours"]))] + [tile(v["workdays"], "tile_workdays")], "tiles ctx")
    # the uplift tile sits with its own section, under its caveat, not with the headline tiles (the organiser, 2026-12-02)
    S.append("<section>" + p("intro", "lead") + context + tiles([
        tile(v["zero"], "tile_zero"), tile(v["hz_est"], "tile_horizon")])
        + (f'<details class="read" open><summary>{say(C["read_h"])}</summary><dl>' + "".join(f'<dt data-e="read.{i}.0">{say(t)}</dt><dd data-e="read.{i}.1">{say(d, v)}</dd>' for i, (t, d) in enumerate(reads))
           + "</dl></details>" if C["read"] else "") + "</section>")

    # who started the work and what ran unattended: three panels in one row, their notes underneath
    S.append("<section>" + h2("who_h") + tiles([tile(v["who_agent"], "who_tile")] + [tile(x, "away_tiles", i) for i, x in enumerate((v["away_pct"], v["longest"]))])
             + p("away_lead") + "</section>")

    S.append("<section>" + head("sub") + tiles([tile(x, "sub_tiles", i) for i, x in enumerate((v["conc_peak"], v["conc_avg"], v["sub_task_share"], v["conc_two_share"]))])
             + "</section>")

    S.append("<section>" + h2("kinds_h") + tiles([tile(v["up_done"], "tile_uplift")]) + p("kinds_caveat") + p("kinds_lead", "lead") + p("kinds_how")
             + f'<button type="button" class="plain" id="kinds-all" data-a="{E(C["kinds_open"])}" data-b="{E(C["kinds_close"])}">'
             f'{E(C["kinds_open"])}</button>' + kinds_table(f, titles, check) + "</section>")

    mapped = len(f["touch"]) >= MIN_MAP and f["touch_all"]
    S.append("<section>" + head("touch")
             + (f'<div class="chart narrow">{touch_svg(f["touch"], f["touch_all"])}</div>{touch_descs(f["touch"])}'
                if mapped else p("touch_none", "")) + "</section>")

    if f["attention"]:
        S.append("<section>" + head("rank") + rank_table(f) + "</section>")

    def where(k):   # the task types where this happens most: the top FRICTION_TOP, unclassified tasks last
        top = sorted(fr["types"].get(k, [])[:FRICTION_TOP], key=lambda t: t["code"] == "0")
        if not top:
            return ""
        return (f'<details><summary>{E(C["friction_where"])}</summary><ul>'
                + "".join(f"<li>{E(type_label(t))}: {t['n']:,}</li>" for t in top) + "</ul></details>")
    S.append("<section>" + head("friction") + '<dl class="counts">'
             + "".join(f"<div><dt>{'n/a' if fr[k] is None else f'{fr[k]:,}'}</dt><dd>{E(label)}{where(k)}</dd></div>" for k, label in C["friction_items"].items()) + "</dl></section>")

    # under Friction: the task types where the person had to step in because of an agent mistake, and what went wrong
    # there (the intervention reasons judge; the organiser's redesign, 2026-11-27)
    S.append("<section>" + h2("why_h") + p("why_lead", "lead") + (p("why_split") if wy else "")
             + (step_in_table(f, titles) if wy and wy["gates"]["mistake"] else "") + "</section>")

    # what it cost comes after friction and the step-ins (the organiser, 2026-11-27)
    models = [(m, x) for m, x in f["by_model"] if x > 0][:5]
    S.append("<section>" + head("cost") + tiles([tile(x, "cost_tiles", i) for i, x in enumerate((v["cost"], v["cost_per_done"]))])
             + (p("cost_kinds") + cost_table(f) if f["buckets"] else "")
             + (p("cost_models") + bars([(m, "", x, f"{usd(x)} ({pct(x / f['cost']) if f['cost'] else 'n/a'})") for m, x in models]) if models else "") + "</section>")

    if C["limits"]:
        S.append("<section>" + h2("limits_h") + '<ul class="plainlist">' + "".join(f'<li data-e="limits.{i}">{say(x, v)}</li>' for i, x in enumerate(C["limits"])) + "</ul></section>")

    if files:
        S.append("<section>" + h2("share_h") + p("share_lead")
                 + p("share_how", "") + '<ol class="plainlist">'
                 + f'<li data-e="share_steps.0">{say(C["share_steps"][0], v)}</li>'
                 + f'<li><span data-e="share_steps.1">{say(C["share_steps"][1], v)}</span><div class="scroll"><table class="prose"><thead><tr>'
                 + "".join(f"<th>{E(x)}</th>" for x in C["share_names_cols"]) + "</tr></thead><tbody>"
                 + "".join(f'<tr><td data-e="share_names.{k}.0">{say(a_, v)}</td><td data-e="share_names.{k}.1">{say(b_, v)}</td></tr>' for k, (a_, b_) in enumerate(C["share_names"]))
                 + "</tbody></table></div></li>"
                 + f'<li><span data-e="share_steps.2">{say(C["share_steps"][2], v)}</span><ul class="plainlist">'
                 + "".join(f'<li data-e="share_checks.{k}">{say(x, v)}</li>' for k, x in enumerate(C["share_checks"])) + "</ul></li></ol>"
                 + '<div class="scroll"><table><thead><tr><th>File</th><th>Rows</th><th style="text-align:left">Contents</th></tr></thead><tbody>'
                 + "".join(f'<tr><td><code>{E(name)}</code></td><td>{f"{k:,}" if k is not None else ""}</td><td style="text-align:left;white-space:normal">{E(what)}</td></tr>'
                           for name, k, what in files) + "</tbody></table></div>"
                 f"<p><b>{say(C['share_stay'])}</b></p>" + '<ul class="plainlist">' + "".join(f"<li>{E(x)}</li>" for x in not_shared) + "</ul>" + p("share_check", "").replace(E(details), f'<a href="{E(details)}">{E(details)}</a>')
                 + "".join(f"<p>{E(c.replace('**', '').replace('`', ''))}</p>" for c in closing.split("\n\n") if c.strip())
                 + (p("share_cost") if sum(jc.values()) else "") + "</section>")

    view = "\n".join(S) + f"<footer data-e=\"footer\">{say(C['footer'])}</footer>"
    if _view:   # one set of numbers, for the page that holds two
        return view
    if with_tag is not None:
        other = page(with_tag, files, not_shared, closing, where, banner, details=details, titles=titles, check=check, _view=True)
        # the second view is the same page again: its ids get a letter in front so every id stays unique
        other = re.sub(r' (id|data-parent)="', r' \1="a', other)
        n_tag = with_tag["tasks"] - f["tasks"]
        switch = (f'<label class="switch"><input type="checkbox" id="with-tag"> <span data-e="tag_toggle">{say(C["tag_toggle"])}</span></label>'
                  f'<p class="note" data-e="tag_note">{say(C["tag_note"], dict(tag_tasks=f"{n_tag:,}"))}</p>')
        view = f'<div class="switchbar">{switch}</div><div class="view" data-view="logs">{view}</div><div class="view" data-view="all" hidden>{other}</div>'
    body = '<div class="wrap">' + view + '</div><div id="tip" hidden></div>'
    inner = ('<title>Your coding-agent month</title>\n<meta name="claude:viewport-fit-sides" content="cover">\n'
             f"<style>{CSS}</style>\n{body}\n<script>{JS}</script>\n")
    if not full:
        return inner
    return ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n'
            + inner.replace("</style>\n", "</style>\n</head><body>\n", 1) + "</body></html>\n")


def headlines(f):
    """The page's headline numbers as plain lines, for whoever runs the skill to read out. Same numbers and labels as
    the context row (with agent workdays) and the three headline panels."""
    a = f["all"]
    return [f"{f['sessions']:,} sessions, {f['tasks']:,} tasks, {f['subagent_runs']:,} sub-agent runs",
            f"{share(a['done'], a['judged'])} of the {a['judged']:,} judged tasks completed",
            f"{hrs(f['human_hours'])} of the person's active time, {hrs(f['agent_hours'])} of agent active time",
            f"{f['workdays']:.2f} " + COPY["tile_workdays"][0] if f["workdays"] is not None else "agent workdays: n/a",
            f"{share(a['zero'], a['iv_judged'])} " + COPY["tile_zero"][0],
            f"{span(f['horizon_est'])}: " + COPY["tile_horizon"][0],
            f"{times(f['uplift_done']['ratio'])} " + COPY["tile_uplift"][0],
            f"{usd(f['cost'])} of usage at API list prices"]


def write(path, f, files=None, not_shared=(), closing="", where="the share folder", banner=None, details="share-details.html", with_tag=None):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page(f, files, not_shared, closing, where, banner=banner, details=details, with_tag=with_tag))
    return path
