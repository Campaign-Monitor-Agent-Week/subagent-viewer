# Subagent viewer

A live page that shows every Claude Code session on this Mac, and on each remote Claude host you can reach over SSH, with the subagents each one started: what they work on, which model they use, what they cost, and whether they are working, waiting for you or stopped. It was built during Agent Week 2026 to watch the `/epic-delivery` orchestrator build Cadence (epic AW-17), and extended to watch the Campaign Director build (epic AW-140), whose agents run on the EC2 hosts `claude-host-1` to `claude-host-4`.

Repository: https://github.com/Campaign-Monitor-Agent-Week/subagent-viewer (visible to members of the Campaign-Monitor-Agent-Week organisation). A mirror stays at https://git.campmon.com/AgentWeek2026/subagent-viewer.

## Run it

1. Get the code, if you do not have it yet:

   ```bash
   git clone https://github.com/Campaign-Monitor-Agent-Week/subagent-viewer.git ~/.claude/tools/subagent-viewer
   ```

2. Start the server:

   ```bash
   python3 ~/.claude/tools/subagent-viewer/server.py
   ```

3. Open http://127.0.0.1:4317.

Options: `--port 4317` and `--project aw-cadence` (part of the folder name under `~/.claude/projects` to open first, or `all`). It needs Python 3.9 or later and nothing else, plus `rsync` and `ssh` to read remote hosts. It listens on 127.0.0.1 only.

## Watch every Claude host

Run this one command on the laptop:

```bash
python3 ~/.claude/tools/subagent-viewer/server.py --project all
```

Then open http://127.0.0.1:4317. It shows the laptop's sessions and every host's sessions together, each labelled with its host.

- **Which hosts:** by default, every alias in `~/.ssh/config` (and the files it includes) that matches `claude-host-*`. Change the pattern with `--host-pattern`, name hosts with `--hosts claude-host-1,claude-host-3`, or turn hosts off with `--hosts none`.
- **How it reads a host:** every 10 seconds (`--sync-every`) it copies the host's `~/.claude/projects/` and `~/.claude/epic-delivery/` into `~/claude-host-history/<host>/claude/` with `rsync` over SSH. That is the same folder `make claude-host-history` in the CollectiveUnconscious repository copies to. It only reads from the host: it never writes there and does not touch running sessions.
- **Hosts that are stopped or unreachable** show as offline in the header. The viewer keeps showing the sessions it copied before, and tries again every 30 seconds.
- **The `all` view** shows every project on every host with a transcript written in the last 24 hours (`--all-hours`). Pick a single project from the list to see all of its history; the list is grouped by host.
- **Host filter:** the Host list in the header shows one host at a time. Every row in the timeline starts with its host (`laptop`, `host 1` and so on), and the details panel shows the host, whether it is online and when it was last copied.
- **Sessions grouped by ticket:** in "By ticket", a session whose folder name holds one ticket key (for example `cng-AW-1214-saved-trends-for-you`) is grouped under that ticket with its subagents. Other sessions stay in the Sessions group.

SSH must work without a prompt (`ssh claude-host-1 true` returns at once), because the viewer runs SSH in batch mode.

## Run the tests

```bash
python3 -m unittest discover -s tests
```

The tests use fixture folders and a stubbed `rsync`, so they need no host.

## What it shows

- **Timeline**: grouped by ticket (default) or by session, with subagents nested under the agent that started them. Bars are coloured by model. Click the arrow on a group to collapse it; "Hide finished" hides done agents and "Hide closed" hides archived sessions.
- **Resolve**: click ✓ on a row to mark it resolved, or use the Resolve button in the details panel. Resolving a ticket group or a session resolves every agent in it. Resolved items move to a collapsed "Resolved" section at the bottom, where ↺ puts them back, and they stop counting towards "Needs attention". A new agent that starts later in a resolved group shows up as unresolved. The choices are saved in `data/resolved.json`, which git ignores.
- **Merged tickets resolve themselves**: when a ticket has merged (`merged_at` in the epic's `state.json`), or is done with no pull request, every agent for that ticket that started before its `merged_at` moves to Resolved. Agents that start after the merge stay open. Putting one back with ↺ is saved and wins over the merge. An approved ticket that has not merged yet stays open.
- **Ticket stages**: merged (purple), done with no pull request (pale purple), waiting on merge (green: approved, `approved_head` set, no `merged_at` yet), in review (amber), in progress (blue), blocked, human waiting, planned and abandoned. Ticket group bars on the timeline take the stage colour, and the label after the bar names the stage.
- **Ticket grouping**: each subagent's ticket comes from `state.json`, then its ledger row, then a ticket named in its task, then its parent's ticket. Planning agents and anything else get their own groups. Jira sync agents are left out of the page.
- **Status** of each session and subagent, read from the last line of its transcript:

  | Status | Meaning |
  |---|---|
  | running | The model is replying. |
  | in tool | A tool call is open and still inside its expected time. |
  | waiting on subagent | Waiting for a subagent it started. |
  | waiting for you | Asked you a question and is waiting for the answer. |
  | waiting | A tool call is open past its expected time: probably a permission prompt or a stuck command. |
  | stopped | Not finished and nothing written for 10 minutes, or interrupted. |
  | turn ended | Ended its turn. A session here is waiting for your next message. |
  | done | The subagent finished. |
  | closed | The session is archived in the Claude app. Hidden by default. |

- **Details** for the selected row: model, effort, tokens, duration, last tool call and the start of its brief.
- **Decision log** events from `evidence/decision-log.jsonl` in the project, when it exists.
- **epic-delivery ledger**: for an epic whose `state.json` names this project, its ticket stages and its cost ledger, with each ledger row joined to its subagent. Finished orchestrator subagents with no ledger row are flagged.

## Where the data comes from

| Data | Path |
|---|---|
| Session and subagent transcripts | `~/.claude/projects/<project>/` |
| Remote host transcripts and epic state | Copied from each host's `~/.claude/` to `~/claude-host-history/<host>/claude/` |
| Epic state and cost ledger | `~/.claude/epic-delivery/<epic>/state.json` and `ledger.jsonl` |
| Archived flag and session titles | `~/Library/Application Support/Claude/claude-code-sessions/` |
| Decision log | `<project>/evidence/decision-log.jsonl` |

The viewer only reads these files. The app's session files are not a documented format: if an update changes them, archived sessions show as "turn ended" instead.

## Limits

- It cannot tell a permission prompt from a slow command while the tool call is still inside its expected time.
- A remote host's sessions are up to one copy interval (10 seconds by default) behind. While a host is offline, its sessions keep their last copied state, and turn "stopped" after 10 minutes.
- Archived flags and app titles come from the laptop's Claude app only. Sessions on remote hosts never show as closed.
- Transcript token totals count every API call, including repeated cache reads, so they are larger than the ledger's figures. The ledger is the measured cost.
