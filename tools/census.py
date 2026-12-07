"""Census of what Claude Code logs contain, against what the pipeline reads (numbers only, no text).

Counts every record type, system subtype, attachment type, content-block type, origin kind and turnOrigin in the
transcripts (main sessions and sub-agent runs), with the characters of text each holds, and marks each as `read` (the
pipeline uses it), `ignored` (left out on purpose, with the reason) or `UNKNOWN` (not handled and not reviewed). An
UNKNOWN kind that holds text is a candidate bug: it was how the missing mid-turn messages were found (2026-11-26).
Run it on a new organisation's logs before judging: a newer Claude Code version can add kinds.

  python3 tools/census.py                 # ~/.claude (or $CLAUDE_CONFIG_DIR)
  python3 tools/census.py DIR [DIR ...]   # Claude Code config folders (each with projects/)
  --json OUT                              # also write the counts as JSON
"""
import argparse
import collections
import glob
import json
import os

# How the pipeline treats each kind. Keys: "record:<type>", "system:<subtype>", "attachment:<type>",
# "block:<user|assistant>:<type>", "origin:<kind>", "turnOrigin:<value>". Reviewed 2026-11-26.
HANDLING = {
    "record:user": ("read", "messages, tool results, compaction summaries (isCompactSummary), injected text (isMeta)"),
    "record:assistant": ("read", "the agent's text and tool calls; usage and model for cost"),
    "record:system": ("read", "only the subtypes marked read below"),
    "record:attachment": ("read", "only the attachment types marked read below"),
    "record:summary": ("ignored", "a session title Claude Code generates; not part of the conversation"),
    "record:file-history-snapshot": ("ignored", "file backup bookkeeping for undo"),
    "record:queue-operation": ("ignored", "queue bookkeeping; the delivered message is the queued_command attachment"),
    "record:last-prompt": ("ignored", "a copy of the latest prompt for the UI"),
    "record:agent-setting": ("ignored", "the name of the agent definition the session runs as (e.g. a plugin's helper agent); "
                                        "no conversation text (reviewed 2026-12-07)"),
    "system:turn_duration": ("read", "agent working time per turn"),
    "system:compact_boundary": ("read", "marks a compaction; links a continued session to its parent"),
    "attachment:queued_command": ("read", "messages sent while the agent works (since 2026-11-26)"),
    "block:user:text": ("read", "message text"),
    "block:user:tool_result": ("read", "tool results"),
    "block:assistant:text": ("read", "the agent's text"),
    "block:assistant:tool_use": ("read", "tool calls"),
    "origin:human": ("read", "typed by the person"),
    "origin:peer": ("read", "from another agent or session: shown as not typed by the person"),
    "origin:coordinator": ("read", "as peer"),
    "origin:channel": ("read", "a message delivered by a channel plugin (a message board, a chat bridge): counted as another "
                               "agent's unless the participant's sender rules say otherwise (check-my-setup, 2026-12-07)"),
    "origin:task-notification": ("read", "shown as text the coding tool added; starts no turn"),
    "turnOrigin:human": ("read", "a turn the person started"),
    "turnOrigin:sdk": ("read", "a turn a script started"),
    "turnOrigin:scheduled": ("read", "a turn a schedule started"),
    "turnOrigin:peer": ("read", "a turn another agent started"),
    "turnOrigin:task_notification": ("read", "continues a turn"),
    "turnOrigin:system": ("read", "continues a turn"),
    "turnOrigin:host_synthetic": ("read", "continues a turn"),
    # content that reached the agent and can matter to a judge: read since 2026-11-26 (cc.ATTACHMENT_TEXT, capped)
    "attachment:file": ("read", "a file attached to a message (also long pastes saved as a file)"),
    "attachment:edited_text_file": ("read", "a file changed outside the agent: excerpt"),
    "attachment:selected_lines_in_ide": ("read", "lines the person selected in their editor"),
    "attachment:opened_file_in_ide": ("read", "the file open in the person's editor (name only)"),
    "attachment:plan_file_reference": ("read", "a plan file referenced"),
    "attachment:pdf_reference": ("read", "a PDF attached (name only)"),
    "block:user:image": ("read", "a pasted image: a note that it was there (judges get no images)"),
    "block:assistant:thinking": ("ignored", "the agent's reasoning: judges assess what it did and said; large"),
    "block:assistant:fallback": ("ignored", "a fallback marker"),
}
_BOOKKEEPING = ("prompt_snapshot skill_listing invoked_skills instructions deferred_tools_delta total_tokens_reminder hook_success "
                "mcp_instructions_delta deferred_tools_record agent_listing_delta hook_additional_context environment "
                "bash_output_audience_note batching_reminder_sent session_context nested_memory remote_session_change task_status "
                "silent_turn_reminder auto_mode model structured_output compact_file_reference date credential_org task_reminder "
                "thinking_drop command_permissions hook_system_message read_truncation_notice plan_mode goal_status "
                "session_cron_carry diagnostics critical_system_reminder hook_cancelled skill_mention plan_mode_exit "
                "ultra_effort_enter hook_blocking_error unknown_command_fallback fork_briefing auto_mode_exit plan_mode_reentry "
                "dynamic_skill thinking_stripped ultra_effort_exit").split()
for _k in _BOOKKEEPING:   # reviewed 2026-11-26: context the coding tool gives the agent (instructions, tool and skill
    HANDLING.setdefault(f"attachment:{_k}", ("ignored", "context or reminders the coding tool adds, or UI state; no work of the session"))
for _k in ("api-request-blob api-request-shape api-request bridge-session agent-name custom-title atis-latch result mode "
           "permission-mode frame-link file-history-delta artifact-autoreact-ledger session-owner ai-title relocated "
           "worktree-state tools-used artifact-comment-monitor cost-state started isolation-latch history-suppression "
           "dev-mods continued-in fork-context-ref launched pr-link").split():
    HANDLING.setdefault(f"record:{_k}", ("ignored", "app bookkeeping (copies of API requests, titles, modes, links)"))
for _k in ("stop_hook_summary away_summary scheduled_task_fire api_error informational local_command bridge_status "
           "model_refusal_no_fallback model_refusal_fallback permission_retry model_consent_fallback agents_killed").split():
    HANDLING.setdefault(f"system:{_k}", ("ignored", "app notices; the turn and its messages carry the work (api_error and refusals: candidates for a marker)"))


def text_len(x):
    """Characters of text in any JSON value (strings only, all levels)."""
    if isinstance(x, str):
        return len(x)
    if isinstance(x, dict):
        return sum(text_len(v) for v in x.values())
    if isinstance(x, list):
        return sum(text_len(v) for v in x)
    return 0


def files(root):
    p = os.path.join(root, "projects")
    return glob.glob(os.path.join(p, "*", "*.jsonl")) + glob.glob(os.path.join(p, "*", "*", "subagents", "**", "*.jsonl"), recursive=True)


def census(roots):
    n, chars, versions = collections.Counter(), collections.Counter(), collections.defaultdict(set)
    for root in roots:
        for f in files(root):
            for line in open(f, errors="replace"):
                try:
                    r = json.loads(line)
                except ValueError:
                    n["(unparsable line)"] += 1
                    continue
                t = r.get("type") or "(none)"
                keys = [f"record:{t}"]
                if t == "system":
                    keys.append(f"system:{r.get('subtype') or '(none)'}")
                if t == "attachment":
                    a = r.get("attachment") or {}
                    keys.append(f"attachment:{a.get('type') or '(none)'}")
                o = r.get("origin")
                if isinstance(o, dict) and o.get("kind"):
                    keys.append(f"origin:{o['kind']}")
                a = r.get("attachment") if t == "attachment" else None
                if isinstance(a, dict) and isinstance(a.get("origin"), dict) and a["origin"].get("kind"):
                    keys.append(f"origin:{a['origin']['kind']}")
                if r.get("turnOrigin"):
                    keys.append(f"turnOrigin:{r['turnOrigin']}")
                tl = text_len(r.get("message") if t in ("user", "assistant") else r)
                for k in keys:
                    n[k] += 1
                    chars[k] += tl if not k.startswith(("origin:", "turnOrigin:")) else 0
                    if r.get("version"):
                        versions[k].add(r["version"])
                c = (r.get("message") or {}).get("content") if t in ("user", "assistant") else None
                for b in c if isinstance(c, list) else []:
                    if isinstance(b, dict):
                        k = f"block:{t}:{b.get('type') or '(none)'}"
                        n[k] += 1
                        chars[k] += text_len(b)
    return n, chars, versions


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("roots", nargs="*")
    ap.add_argument("--json")
    a = ap.parse_args()
    roots = a.roots or [os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")]
    n, chars, versions = census(roots)
    rows = []
    for k in sorted(n, key=lambda k: (k.split(":")[0], -chars[k], -n[k])):
        h, why = HANDLING.get(k, ("UNKNOWN", ""))
        if k.startswith("block:") and k not in HANDLING:
            h, why = "UNKNOWN", "a content-block type the pipeline does not render"
        rows.append(dict(kind=k, records=n[k], text_chars=chars[k], handling=h, why=why,
                         versions=f"{min(versions[k])}..{max(versions[k])}" if versions[k] else ""))
    print(f"| Kind | Records | Text characters | Handling | Versions | Why |\n|---|---|---|---|---|---|")
    for r in rows:
        flag = "**UNKNOWN**" if r["handling"] == "UNKNOWN" and r["text_chars"] else r["handling"]
        print(f"| {r['kind']} | {r['records']:,} | {r['text_chars']:,} | {flag} | {r['versions']} | {r['why']} |")
    unknown = [r for r in rows if r["handling"] == "UNKNOWN" and r["text_chars"]]
    print(f"\n{len(unknown)} kind(s) hold text and are not reviewed: "
          + ", ".join(f"{r['kind']} ({r['text_chars']:,} chars)" for r in sorted(unknown, key=lambda r: -r["text_chars"])))
    if a.json:
        json.dump(rows, open(a.json, "w"), indent=1)


if __name__ == "__main__":
    main()
