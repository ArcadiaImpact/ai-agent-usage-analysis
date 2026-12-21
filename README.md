# How much AI research work do we hand off to coding agents?

A study by the Arcadia Impact Alignment Team. Thank you for taking part.

This repository is a Claude Code plugin. Its skill analyses your last 30 days of Claude Code and Codex logs **on your
own machine**, shows you a short report, and prepares one zip file of numbers and fixed labels that you can choose to
share with us. Taking part is voluntary, and nothing reaches us unless you upload it.

## Before you start

- **Claude Code**, recently updated (`claude update`).
- **Python 3.9 or newer** (`python3 --version`).
- **Your study API key.** Your organisation gives it to you or, if you signed up on your own, you get it from Arcadia
  Impact on the study website. The analysis is billed to it, and Arcadia Impact covers the cost. Do not use any other
  key or your Claude plan, and do not paste the key into a Claude conversation: the
  skill gives you a command to save it in your own terminal.
- **The machine where you use Claude Code most.** The skill reads only the logs on the machine it runs on. This
  might be a remote machine, such as a cluster or cloud box you work on over SSH, rather than your laptop: if so,
  install the plugin and run the skill there, ideally inside `tmux` or `screen` so the analysis keeps running if
  your connection drops.
- **Optional, for your Slack threads with Claude:** your organisation has enabled the Slack connector, you have
  connected your own Slack account at claude.ai > Customize > Connectors, and you are signed in to Claude Code with
  your claude.ai account (not an API key).

## How to take part

1. **Install the plugin.** In Claude Code, run:

   ```
   /plugin marketplace add ArcadiaImpact/ai-agent-usage-analysis
   /plugin install agent-logs-analysis@arcadia-agent-logs
   ```

   If `/plugin` is not available (for example in the VS Code panel), run the same commands in a terminal as
   `claude plugin marketplace add …` and `claude plugin install …`. You need access to this GitHub repository.
2. **Start a new Claude Code session** and say **"analyse my logs"**.
3. **Follow the skill.** Setting up takes around 5 minutes. The skill describes the study and asks whether to include
   your Slack threads with Claude. It then gives you a command to save your API key, and shows how long the analysis
   will take and what it will cost. Your final yes starts it.
4. **Read your report.** When the analysis finishes, `report.html` opens in your browser. It is for you only.
5. **Decide whether to share.** The skill shows you where the zip file is and what is in it. Open it and look before
   sharing. To share, go back to this study's web interface to find the upload field, and upload only the zip there.

6. **Optional: clean up.** After uploading (or deciding not to), say **"clean up my study files"**. The skill shows
   you a list of the working copies it left in `~/ai-log-research` (the text of your sessions, your prompts, task
   titles and the judges' answers) and deletes them only after your yes. Your report and the zip stay. Afterwards
   Claude can no longer go through your results with you task by task, and analysing the same logs again would be a
   full new run.
7. **Uninstall the plugin** when you are done (the cleanup offers to do this for you). In Claude Code, run:

   ```
   /plugin uninstall agent-logs-analysis@arcadia-agent-logs
   ```

   If `/plugin` is not available (for example in the VS Code panel or the desktop app), run this in a terminal:

   ```
   claude plugin uninstall agent-logs-analysis@arcadia-agent-logs
   ```

   Until then the plugin's safety check runs before every tool call in Claude Code. Sessions that are already open
   keep the plugin until you close them and start again.

**Time:** a few minutes of your attention. The analysis runs on its own, from a few minutes to a few hours depending
on how much you use coding agents. You don't need to watch it, but the machine must stay on and awake, with the
Claude Code window open, until it finishes. While it runs, a page in your browser shows roughly how far it has got
and how long is left, and you can ask Claude how it is going. If it is interrupted, running it again picks up where it
stopped.

**Cost:** the skill tells you the expected cost before it starts. It scales with how much text your sessions hold.
The judge model is Claude Opus 5.5, billed to your study API key at API list prices,
and Arcadia Impact covers the cost.

## What you get

Results go to `~/ai-log-research/analysis-<date>/`:

- **`all_outputs/report.html`:** your report. Among other things: how many tasks you handed to agents, your active
  time against your agents' active time, agent workdays per researcher workday (OpenAI's measure), how many tasks
  were completed with no interventions from you, the task length agents complete half the time without
  interventions, an estimated labour uplift, your work by kind of research and task type, where you had to step in
  and why, and parallel and unattended agent work. "How to read this page" at the top defines each measure.
- **`all_outputs/share-details.html`:** every file and field you would share, with its first rows exactly as they
  would be shared.
- **`share-<id>.zip`:** the only file meant for upload, next to the `all_outputs` folder.
- **`all_outputs/work/`:** working copies that never leave your machine: the text of your sessions, your prompts,
  task titles and the judges' answers. The optional cleanup deletes this folder.

## Questions

Contact the study organisers. If anything in the run looks wrong, stop it and tell us rather than editing the
plugin: everyone must run identical code for the results to be comparable.
