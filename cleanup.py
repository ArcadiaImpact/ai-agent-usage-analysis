"""`skill_run.py cleanup`: delete what the study's skills wrote on this machine, except the zip to upload and the
participant's own report (2026-12-21, skills/clean-up-my-study-files/SKILL.md). Standard library only.

What goes is session text and what was derived from it: work/ (transcript text, prompts, shell commands, task titles,
the judges' answers), slack/ (thread text), the estimate and progress files, and check-my-setup's working copies.
share/ goes too, as a second copy of the zip, but only while a zip that opens sits beside all_outputs.
What stays: report.html, the details pages it links to, the zip, and the saved sender rules.

This file deletes things on a participant's machine, so every rule here errs towards doing nothing:

  1. Fixed names only. In a results folder it removes the entries named in TREES and FILES and nothing else. A name
     it does not know is left where it is and listed. TREES are folders that only the kit writes into (work/ is
     pipeline.py's and ccusage.py's CCUSAGE_WORK); they go whole, whatever is in them.
  2. Only folders that are ours. A results folder is <base>/analysis-<date>/all_outputs, by name and by place, with
     the base resolved first. current.txt is read as a claim and checked the same way, never trusted. The base may not
     be the home folder, a folder above it, or the root (AI_LOG_RESEARCH_HOME can be set to anything).
  3. No links. A results folder, or anything to delete, that is a symbolic link stops the whole run. Inside a tree a
     link is removed as a link; what it points to is never opened (shutil.rmtree).
  4. Not while an analysis runs, and not an unfinished run unless that was asked for (--discard-unfinished): its judge
     calls were paid for and there is no report or zip yet.
  5. Show first. Without --confirm nothing is deleted: it prints every path and a code made from those paths.
     `--confirm CODE` builds the list again and deletes only if it gives the same code.
  6. Any refusal deletes nothing at all. Deleting says what went, what stayed and what failed.

It never looks at ~/.claude or ~/.codex, the saved key or share-ids.json. Deleting here is ordinary deletion: backups,
synced copies and disk recovery are out of its reach, and the texts for participants say so."""
import glob
import hashlib
import json
import os
import re
import shutil
import stat
import time
import zipfile

RUN_NAME = re.compile(r"analysis-\d{4}-\d{2}-\d{2}(-\d+)?\Z")   # skill_run.out_dir
ALL = "all_outputs"                                             # skill_run.ALL
TREES = (("work", "transcript text, your prompts, task titles and the judges' answers"),
         ("slack", "the text of your Slack threads with Claude"),
         ("share.partial", "a share folder that was never finished"),
         ("share", "an unpacked copy of the zip you upload; the zip itself is kept, see `keep`"))
NEEDS_ZIP = ("share",)   # deleted only while the zip that holds the same files is there and opens
FILES = (("estimate.json", "the size and cost estimate"), ("progress.html", "the progress page"),
         ("progress.json", "the progress page's numbers"), ("progress.html.tmp", "the progress page"),
         ("progress.json.tmp", "the progress page's numbers"))
KEEP = ("report.html", "share-details.md", "share-details.html")
STALE_MIN = 3   # progress_page.STALE_MIN: a "running" progress file rewritten within this many minutes means `analyze` is running


class Refused(Exception):
    """Something is not as a folder made by the kit would be. Nothing is deleted."""


def kind(path):
    """'none', 'link', 'dir', 'file' or 'other', without following a link."""
    try:
        m = os.lstat(path).st_mode
    except FileNotFoundError:
        return "none"
    return "link" if stat.S_ISLNK(m) else "dir" if stat.S_ISDIR(m) else "file" if stat.S_ISREG(m) else "other"


def tree_size(path):
    """Bytes under a folder, counting a link as a link."""
    total = 0
    with os.scandir(path) as it:
        for e in it:
            total += tree_size(e.path) if e.is_dir(follow_symlinks=False) else e.stat(follow_symlinks=False).st_size
    return total


def mb(n):
    return f"{n / 1e6:.1f} MB" if n >= 1e5 else f"{max(1, round(n / 1e3))} KB" if n else "empty"


def safe_base(base):
    """The base folder with links resolved, or None when there is none. Refused when deleting below it could reach
    files that are not the study's."""
    real = os.path.realpath(base)
    if not os.path.isdir(real):
        return None
    home = os.path.realpath(os.path.expanduser("~"))
    if real == os.path.dirname(real):
        raise Refused(f"the study's folder is set to {real}, the top of the disk")
    if real == home or home.startswith(real.rstrip(os.sep) + os.sep):
        raise Refused(f"the study's folder is set to {real}, which is your home folder or a folder above it")
    return real


def run_folder(base, name):
    """<base>/<name>/all_outputs when it is a results folder by name and neither level is a link, else None."""
    if not RUN_NAME.match(name):
        return None
    top, out = os.path.join(base, name), os.path.join(base, name, ALL)
    if kind(top) == "link" or kind(out) == "link":
        raise Refused(f"{out if kind(out) == 'link' else top} is a link, not a folder this skill made")
    return out if kind(top) == "dir" and kind(out) == "dir" else None


def current_run(base, pointer):
    """The name of the results folder current.txt names, or None when there is none. The file is plain text that
    anything could have written: the folder must be a results folder of this base."""
    if kind(pointer) != "file":
        return None
    with open(pointer, encoding="utf-8") as fh:
        claimed = fh.read().strip()
    if not claimed or kind(claimed) == "none":
        return None
    real = os.path.realpath(claimed)
    name = os.path.basename(os.path.dirname(real))
    if os.path.basename(real) != ALL or os.path.dirname(os.path.dirname(real)) != base or not RUN_NAME.match(name):
        raise Refused(f"current.txt names {claimed}, which is not a results folder inside {base}")
    if run_folder(base, name) is None:
        raise Refused(f"current.txt names {claimed}, which is not a results folder this skill made")
    return name


def zip_ok(out):
    """True when the zip to upload sits next to all_outputs and opens."""
    for p in glob.glob(os.path.join(glob.escape(os.path.dirname(out)), "share-*.zip")):
        try:
            if kind(p) == "file":
                with zipfile.ZipFile(p) as z:
                    if z.testzip() is None:
                        return True
        except (OSError, zipfile.BadZipFile):
            pass
    return False


def running(out, now=None):
    try:
        with open(os.path.join(out, "progress.json"), encoding="utf-8") as fh:
            s = json.load(fh)
        return s.get("state") == "running" and ((now or time.time()) - float(s["updated"])) < STALE_MIN * 60
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def look(base, name):
    """One results folder: what would go (path, bytes, what it is), what stays, what is not ours, and how far it got."""
    out = run_folder(base, name)
    if out is None:
        return None
    go, has_zip = [], zip_ok(out)
    for names, want in ((TREES, "dir"), (FILES, "file")):
        for n, what in names:
            p = os.path.join(out, n)
            k = kind(p)
            if k == "none" or (n in NEEDS_ZIP and not has_zip and k == want):
                continue
            if k != want:
                raise Refused(f"{p} should be a {'folder' if want == 'dir' else 'file'} and is a {k}")
            go.append((p, tree_size(p) if want == "dir" else os.lstat(p).st_size, what))
    known = {n for n, _ in TREES + FILES} | set(KEEP)
    return dict(name=name, out=out, go=go,
                keep=[n for n in KEEP + (() if has_zip else NEEDS_ZIP) if kind(os.path.join(out, n)) != "none"],
                unknown=sorted(n for n in os.listdir(out) if n not in known),
                finished=(kind(os.path.join(out, "work", "analysis_complete.json")) == "file"
                          and kind(os.path.join(out, "report.html")) == "file" and has_zip),
                has_zip=has_zip, running=running(out))


def setup_copies(base):
    """check-my-setup's working copies of the logs (<base>/setup/work); the saved sender rules beside them stay."""
    top, p = os.path.join(base, "setup"), os.path.join(base, "setup", "work")
    if kind(top) == "link" or kind(p) == "link":
        raise Refused(f"{p if kind(p) == 'link' else top} is a link, not a folder this skill made")
    if kind(top) != "dir" or kind(p) == "none":
        return []
    if kind(p) != "dir":
        raise Refused(f"{p} should be a folder and is a {kind(p)}")
    return [(p, tree_size(p), "check-my-setup's working copies of your logs")]


def plan(base, pointer, discard=False):
    """Everything the two choices would delete: `now` (this run and check-my-setup's copies) and `older` (earlier
    runs). `held` is a run that is left alone, with the reason."""
    cur = current_run(base, pointer)
    runs = [r for r in (look(base, n) for n in sorted(os.listdir(base))) if r]
    busy = [r for r in runs if r["running"]]
    if busy:
        raise Refused(f"an analysis is running in {busy[0]['out']}. Wait until it has finished, or stop it first")
    now, older, held = [], [], None
    for r in runs:
        if r["name"] != cur:
            older.append(r)
        elif r["go"] and not r["finished"] and not discard:
            held = r
        else:
            now.append(r)
    return dict(base=base, current=cur, now=now, older=older, held=held, setup=setup_copies(base))


def paths(p, with_older):
    return sorted([t[0] for r in p["now"] + (p["older"] if with_older else []) for t in r["go"]] + [t[0] for t in p["setup"]])


def code(p, with_older):
    """Eight characters made from the exact paths: `--confirm` deletes only a list that still gives this code."""
    ps = paths(p, with_older)
    return hashlib.sha256("\n".join(["older" if with_older else "now"] + ps).encode()).hexdigest()[:8] if ps else None


def say(line=""):
    print(f"cleanup: {line}" if line else "cleanup:")


def show_run(r, title):
    say(title)
    for path, size, what in r["go"]:
        say(f"  delete   {path}  ({mb(size)}: {what})")
    if not r["go"]:
        say("  nothing to delete here: already clean")
    zips = sorted(os.path.basename(z) for z in glob.glob(os.path.join(glob.escape(os.path.dirname(r["out"])), "share-*.zip")))
    kept = r["keep"] + ([f"{z} (the zip you upload)" for z in zips] if r["has_zip"] else [])
    if kept:
        say("  keep     " + ", ".join(kept))
    if r["unknown"]:
        say("  not this skill's, left alone: " + ", ".join(r["unknown"]))


def show(p, discard):
    say("NOTHING HAS BEEN DELETED. This is what the cleanup would delete and keep.")
    say()
    for r in p["now"]:
        if not r["finished"] and r["go"]:
            say(f"WARNING: the run in {r['name']} has no finished report and zip. Deleting it discards the analysis so far, "
                "including judge calls already paid for.")
        show_run(r, f"This run ({r['name']}):")
    if p["held"]:
        r = p["held"]
        say(f"This run ({r['name']}) is NOT in the list: its analysis has not finished, or its report and zip have not "
            "been written, so deleting it would discard the analysis so far.")
        say("  To finish it, run `analyze` and then `report`. To discard it instead, run `cleanup --discard-unfinished`.")
    if not p["now"] and not p["held"]:
        say("This run: no results folder found.")
    if p["setup"]:
        say("check-my-setup:")
        for path, size, what in p["setup"]:
            say(f"  delete   {path}  ({mb(size)}: {what})")
        say("  keep     sender-rules.json, if you saved rules")
    if p["older"]:
        say()
        say(f"Earlier runs on this machine ({len(p['older'])}), deleted only if you choose to:")
        for r in p["older"]:
            show_run(r, f"Earlier run ({r['name']}{'' if r['finished'] or not r['go'] else ', never finished'}):")
    say()
    extra = " --discard-unfinished" if discard else ""
    a, b = code(p, False), code(p, True)
    if not paths(p, True):
        say("There is nothing to delete.")
        return
    if a:
        say(f"To delete this run's files and nothing else:   cleanup{extra} --confirm {a}")
    if paths(p, True) != paths(p, False):
        say((f"To delete this run's files and the earlier runs': cleanup{extra} --confirm {b}" if a else
             f"To delete the earlier runs' files:   cleanup{extra} --confirm {b}"))
    say("Anything not marked `delete` above is not touched. Your Claude Code and Codex logs are never touched.")


def delete(p, with_older):
    """Delete the listed paths, each checked once more just before it goes. Returns the number that failed."""
    done, failed = 0, 0
    todo = [t for r in p["now"] + (p["older"] if with_older else []) for t in r["go"]] + p["setup"]
    for path, size, _ in todo:
        try:
            k = kind(path)
            if k == "dir":
                shutil.rmtree(path)   # does not follow links; refuses a path that is itself a link
            elif k == "file":
                os.unlink(path)
            else:
                raise OSError(f"it is now a {k}")
            say(f"deleted  {path}  ({mb(size)})")
            done += size
        except OSError as ex:
            failed += 1
            say(f"NOT deleted  {path}: {ex}")
    say(f"{mb(done)} deleted." if not failed else f"{mb(done)} deleted; {failed} item(s) could NOT be deleted, see above.")
    for r in p["now"] + (p["older"] if with_older else []):
        kept = [os.path.join(r["out"], n) for n in r["keep"]]
        if kept:
            say(f"kept in {r['name']}: " + ", ".join(os.path.basename(k) for k in kept) + (" and the zip beside all_outputs" if r["has_zip"] else ""))
    say("This removed the files from the study's folder. It cannot reach backups or synced copies of that folder, and "
        "the Claude Code or Codex logs of your sessions are yours and were not touched.")
    return failed


def main(base, pointer, confirm=None, discard=False):
    """Returns the exit status: 0 done or listed, 1 something could not be deleted, 2 refused."""
    try:
        real = safe_base(base)
        if real is None:
            say(f"there is no study folder at {base}: nothing to delete.")
            return 0
        if not confirm:
            show(plan(real, pointer, discard), discard)
            return 0
        for d in ((discard,) if discard else (False, True)):   # the code alone says which list was shown
            p = plan(real, pointer, d)
            for with_older in (False, True):
                if code(p, with_older) == confirm.strip().lower():
                    return 1 if delete(p, with_older) else 0
        raise Refused(f"the code {confirm} does not match what is in the folders now. Run `cleanup` again to see the "
                      "current list and its code")
    except Refused as ex:
        say(f"REFUSED, nothing was deleted: {ex}.")
        return 2
    except OSError as ex:   # a folder that cannot be read while the list is built: before anything is deleted
        say(f"REFUSED, nothing was deleted: a folder could not be read ({ex}).")
        return 2
