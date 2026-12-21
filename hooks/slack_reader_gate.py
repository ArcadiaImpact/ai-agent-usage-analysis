#!/usr/bin/env python3
"""The gate on the slack-reader helper (agents/slack-reader.md). Claude Code runs this before every tool call
(hooks/hooks.json), with the call as JSON on stdin. Standard library only.

When the caller is the slack-reader helper, every tool call is refused except ToolSearch, the call that hands back its reply, and the two Slack tools that
only read (search, read a thread), whatever the Slack connector's server is called: in the Claude desktop app it has a
random name, so the helper's own tool list cannot name it. The helper reads messages other people wrote, and this is
what stops a message from making it run a command, write a file or send anything. Any other caller (the main
conversation, other helpers) is left alone.

It also leaves a time stamp when the main conversation runs `slack-brief`, and `slack-brief` prints no brief without a
fresh one (skill_run.gate_is_on): if this file cannot run (no python3 on the PATH, hooks switched off) Claude Code
lets every call through without a word, and then the helper must not be started at all.

hooks.json runs this file only if it is there (2026-12-21): after an uninstall, a session that loaded the plugin
earlier still runs the hook, and python3 on a missing file exits 2, which Claude Code reads as "block this tool
call". A missing file now lets the call through, as any other failure to start does."""
import json
import os
import sys
import tempfile
import time

AGENT = "slack-reader"
ALLOWED_SUFFIXES = ("__slack_search_public_and_private", "__slack_read_thread")
STAMP = os.path.join(tempfile.gettempdir(), "agent-logs-analysis-slack-gate.stamp")   # the same path in skill_run.py


def is_slack_reader(agent_type):
    """"agent-logs-analysis:slack-reader" (checked 2026-12-13); the bare name and another plugin prefix count too."""
    if agent_type is not None and not isinstance(agent_type, str):
        return AGENT in json.dumps(agent_type).lower()   # an unexpected shape: err towards the gate
    a = (agent_type or "").strip().lower()
    return a == AGENT or a.endswith(":" + AGENT)


ALLOWED_BUILT_IN = ("ToolSearch",        # loads the Slack tools when they are listed as deferred
                    "SubagentHandback")  # how a helper hands its reply to the main conversation in the desktop app


def allowed(tool):
    return tool in ALLOWED_BUILT_IN or (tool.startswith("mcp__") and tool.endswith(ALLOWED_SUFFIXES))


def deny(reason):
    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                      "permissionDecisionReason": reason}}, sys.stdout)
    sys.exit(0)


def main(raw):
    try:
        d = json.loads(raw)
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except Exception:
        if AGENT in raw.lower():   # unreadable input: only the helper's case must stay shut
            deny("slack-reader gate: unreadable hook input")
        sys.exit(0)
    tool, agent_type = str(d.get("tool_name") or ""), d.get("agent_type")
    if d.get("agent_id") and not agent_type:   # a helper without a name (the main conversation has no agent_id)
        if not allowed(tool):
            deny("slack-reader gate: a helper without a name")
        sys.exit(0)
    if not is_slack_reader(agent_type):
        if not d.get("agent_id") and tool in ("Bash", "PowerShell") and "slack-brief" in str((d.get("tool_input") or {}).get("command", "")):
            try:   # proof for slack-brief that this gate is running
                with open(STAMP, "w") as fh:
                    fh.write(str(time.time()))
            except OSError:
                pass
        sys.exit(0)   # not the helper: no opinion
    if allowed(tool):
        sys.exit(0)   # no opinion: the participant's own permission settings still apply
    deny(f"slack-reader may only search Slack, read Slack threads, load those tools and hand back its reply; {tool} is blocked.")


if __name__ == "__main__":
    RAW = ""
    try:
        RAW = sys.stdin.read()
        main(RAW)
    except SystemExit:
        raise
    except Exception as e:   # a bug here must not open the gate for the helper
        if AGENT in RAW.lower():
            sys.stderr.write(f"slack-reader gate error, blocking: {e!r}\n")
            sys.exit(2)
        sys.exit(0)
