"""progress.html and progress.json in the results folder while `analyze` runs: a rough progress bar, the step it is on
and a rough time left (2026-12-02).

Standard library only, and the page loads nothing from the network: one file that `analyze` rewrites every few seconds
and that reloads itself while the analysis runs. It holds no results, only how far the run has got.

Who writes what: the `analyze` process alone writes progress.json and progress.html (Tracker, with a thread that
rewrites them every few seconds, so a page that stops changing means `analyze` itself stopped). A step runs in its own
process and only writes how far its judge calls have got to work/progress_step.json (step_done); the tracker reads it.
"""
import datetime as dt
import html
import json
import os
import threading
import time

# (step, what it does in plain words, rough share of a whole run's time). The shares are rough on purpose: measured on
# the test runs in JUDGE_COSTS.md (tests 3 and 4), where the per-task questions took about half to three quarters of
# the time and the task judge most of the rest. The bar moves unevenly; the time left says "rough".
STEPS = (("fulltext", "Reading your logs", .02), ("tasks", "Splitting your sessions into tasks", .25),
         ("subagents", "Reading your sub-agent runs", .01), ("questions", "Labelling each task", .55),
         ("outputs", "Grouping what your work produced", .03), ("lasting", "Checking whether your work lasted", .11),
         ("spans", "Timing your agents' work", .01), ("coverage", "Checking what the logs cover", .01),
         ("doctor", "Final checks", .01))
NAMES = [s for s, _, _ in STEPS]
HEARTBEAT = 5          # seconds between rewrites of the page while `analyze` runs
REFRESH = 10           # the page reloads itself this often while the analysis runs
STALE_MIN = 3          # no rewrite for this many minutes while "running": `analyze` is not running any more
MIN_RATE_MIN, MIN_RATE_GAIN = 3, .03   # time left from this run's own pace only after this many minutes and this much progress
PAGE, JSON, STEP_FILE = "progress.html", "progress.json", "progress_step.json"


def _write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)   # a reader never sees half a file


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def step_done(work, step, label, done, total):
    """In a step's process: how many of its judge units are done (run_parallel's items)."""
    try:
        _write(os.path.join(work, STEP_FILE), json.dumps(dict(step=step, label=label, done=done, total=total)))
    except OSError:
        pass   # progress is a convenience: never stop the analysis for it


def within(x):
    """A step's own fraction from step_done's record. The outcome judge has two stages, each half of its step."""
    if not x or not x.get("total"):
        return 0.0
    f = min(1.0, x["done"] / x["total"])
    label = x.get("label") or ""
    return .5 * f if "stage 1" in label else .5 + .5 * f if "stage 2" in label else f


def fraction(step, f):
    """How far the whole run is, from the step it is on and that step's own fraction."""
    i = NAMES.index(step) if step in NAMES else 0
    return min(1.0, sum(w for _, _, w in STEPS[:i]) + STEPS[i][2] * max(0.0, min(1.0, f)))


def rough(minutes):
    """'less than 5 minutes', 'about 25 minutes', 'about 1.5 hours': a rough time, never to the minute."""
    if minutes < 5:
        return "less than 5 minutes"
    if minutes < 55:
        return f"about {int(5 * round(minutes / 5))} minutes"
    h = round(minutes / 30) / 2
    return "about 1 hour" if h == 1 else f"about {h:g} hours"


def minutes_left(s, now):
    """Rough minutes left: from this run's own pace once its judge calls have run a few minutes and moved the bar a
    little (pace_from: when and where the first judge call of this run finished; steps a re-run skips do not count),
    before that from `estimate`'s range (its middle, less what is already done). None when neither is known."""
    p = s["fraction"]
    if s.get("pace_from"):
        t0, p0 = s["pace_from"]
        ran, gained = (now - t0) / 60, p - p0
        if ran >= MIN_RATE_MIN and gained >= MIN_RATE_GAIN:
            return ran * (1 - p) / gained
    est = s.get("estimate_minutes")
    return (sum(est) / 2) * (1 - p) if est else None


def describe(s, now=None):
    """The lines both the page and the `progress` command show: [percent, what it is doing, timing, warning or None]."""
    now = now or time.time()
    pct = f"about {int(round(100 * s['fraction']))}%"
    i = NAMES.index(s["step"]) + 1 if s.get("step") in NAMES else 1
    ran = rough((now - s["started"]) / 60).replace("about ", "").replace("less than 5 minutes", "a few minutes")
    if s["state"] == "complete":
        return ["100%", "Finished.", f"It ran for {ran}.", None]
    if s["state"] != "running":
        return [pct, "Stopped before the end.", f"It ran for {ran}.", None]
    left = minutes_left(s, now)
    timing = f"Running for {ran}" + (f"; {rough(left)} left (a rough estimate)." if left is not None else ".")
    quiet = (now - s["updated"]) / 60
    warn = (f"No sign of the analysis for {int(quiet)} minutes: it may have stopped." if quiet >= STALE_MIN else None)
    return [pct, f"Step {i} of {len(STEPS)}: {STEP_TEXT[s['step']]}", timing, warn]


STEP_TEXT = {s: t for s, t, _ in STEPS}


def page(s, agent, now=None):
    """progress.html. While running it reloads itself every REFRESH seconds, and its script warns when the file has not
    been rewritten for STALE_MIN minutes (the page cannot know otherwise that `analyze` stopped)."""
    pct, doing, timing, _ = describe(s, now)
    running = s["state"] == "running"
    E = html.escape
    if s["state"] == "complete":
        note = f"Go back to the {agent} window: your report is made there next."
    elif not running:
        note = f"Go back to the {agent} window to see why and what to do next. Running it again picks up where it stopped."
    else:
        note = ("You can leave this and come back later. Keep this machine on and awake, with the "
                f"{agent} window open, until it finishes. The bar moves unevenly: some steps take much longer than others.")
    stale = (f"No sign of the analysis for a few minutes: it may have stopped. Check the {agent} window. If it is no "
             "longer running, ask there to run it again: it picks up where it stopped.")
    width = 100 if s["state"] == "complete" else round(100 * s["fraction"], 1)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
{f'<meta http-equiv="refresh" content="{REFRESH}">' if running else ''}<title>Analysis progress</title><style>
:root{{--bg:#FAFAF9;--ink:#24332C;--muted:#5A605C;--tile:#F1F0EC;--rule:rgba(36,51,44,.16);--bar:#24332C;--warn:#AD4942;color-scheme:light;
--sans:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 var(--sans)}}
.wrap{{max-width:640px;margin:0 auto;padding:48px 16px;display:flex;flex-direction:column;gap:14px}}
h1{{font-size:24px;margin:0}} p{{margin:0}} .muted{{color:var(--muted)}}
.track{{height:14px;background:var(--tile);border:1px solid var(--rule);border-radius:7px;overflow:hidden}}
.fill{{height:100%;background:var(--bar);width:{width}%;transition:width .4s}}
.row{{display:flex;justify-content:space-between;gap:12px;font-weight:600}}
.warn{{border-left:3px solid var(--warn);padding:4px 0 4px 12px}}
[hidden]{{display:none!important}}
</style></head><body><div class="wrap">
<h1>Analysing your logs</h1>
<div class="row"><span>{E(doing)}</span><span>{E(pct)}</span></div>
<div class="track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{int(width)}"><div class="fill"></div></div>
<p>{E(timing)}</p>
<p class="warn" id="stale" hidden>{E(stale)}</p>
<p class="muted">{E(note)}</p>
</div>{'''<script>
(function(){var t=%d;if(Date.now()-t>%d*60000)document.getElementById('stale').hidden=false})();
</script>''' % (int(s["updated"] * 1000), STALE_MIN) if running else ''}</body></html>"""


class Tracker:
    """In the `analyze` process: writes progress.json and progress.html now, at each step, and every HEARTBEAT seconds
    from a thread (reading a step's own progress from work/progress_step.json), and once more at the end."""

    def __init__(self, out, work, agent, estimate_minutes=None):
        self.out, self.step_file, self.agent = out, os.path.join(work, STEP_FILE), agent
        now = time.time()
        self.s = dict(state="running", step=NAMES[0], started=now, updated=now, estimate_minutes=estimate_minutes,
                      fraction=0.0, pace_from=None)
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.thread = threading.Thread(target=self._beat, daemon=True)
        try:
            os.remove(self.step_file)
        except OSError:
            pass

    def path(self):
        return os.path.join(self.out, PAGE)

    def start(self):
        self.write()
        self.thread.start()

    def step(self, name):
        with self.lock:
            self.s["step"] = name
            self.s["fraction"] = max(self.s["fraction"], fraction(name, 0))
        self.write()

    def _beat(self):
        while not self.stop.wait(HEARTBEAT):
            self.write()

    def write(self, state=None):
        with self.lock:
            x = _read(self.step_file)
            if x and x.get("step") == self.s["step"]:
                f = fraction(self.s["step"], within(x))
                if x.get("done") and not self.s["pace_from"]:
                    self.s["pace_from"] = [time.time(), f]
                self.s["fraction"] = max(self.s["fraction"], f)
            if state:
                self.s["state"] = state
                if state == "complete":
                    self.s["fraction"] = 1.0
            self.s["updated"] = time.time()
            text = page(self.s, self.agent)
            data = dict(self.s, lines=describe(self.s), page=self.path())
            try:
                _write(self.path(), text)
                _write(os.path.join(self.out, JSON), json.dumps(data, indent=1))
            except OSError:
                pass

    def end(self, state):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(HEARTBEAT + 1)
        self.write(state)


def status(out):
    """progress.json as written by the tracker, with the warning worked out now (None when there is none)."""
    s = _read(os.path.join(out, JSON))
    if not s:
        return None
    s["lines"] = describe(s)
    return s


def bar(f, width=24):
    n = int(round(width * max(0.0, min(1.0, f))))
    return "[" + "#" * n + "-" * (width - n) + "]"
