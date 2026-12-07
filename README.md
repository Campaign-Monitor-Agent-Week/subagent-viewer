# Subagent viewer

A live page that shows every Claude Code session on this Mac and the subagents each one started: what they work on, which model they use, what they cost, and whether they are working, waiting for you or stopped. It was built during Agent Week 2026 to watch the `/epic-delivery` orchestrator build Cadence (epic AW-17).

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

Options: `--port 4317` and `--project aw-cadence` (part of the folder name under `~/.claude/projects` to open first). It needs Python 3.9 or later and nothing else. It listens on 127.0.0.1 only.

## What it shows

- **Timeline**: grouped by ticket (default) or by session, with subagents nested under the agent that started them. Bars are coloured by model. Click the arrow on a group to collapse it; "Hide finished" hides done agents and "Hide closed" hides archived sessions.
- **Resolve**: click ✓ on a row to mark it resolved, or use the Resolve button in the details panel. Resolving a ticket group or a session resolves every agent in it. Resolved items move to a collapsed "Resolved" section at the bottom, where ↺ puts them back, and they stop counting towards "Needs attention". A new agent that starts later in a resolved group shows up as unresolved. The choices are saved in `data/resolved.json`, which git ignores.
- **Merged tickets resolve themselves**: when a ticket has merged (`merged_at` in the epic's `state.json`), or is done with no pull request, every agent for that ticket that started before its `merged_at` moves to Resolved. Agents that start after the merge stay open. Putting one back with ↺ is saved and wins over the merge. An approved ticket that has not merged yet stays open.
- **Ticket stages**: merged (purple: `merged_at` set, or done with a pull request), done with no pull request (pale purple), waiting on merge (green: approved but not merged; the approval comes from `approved_head` in `state.json` or from a human decision-log line that approves merging the ticket key or its pull request number), in review (amber), in progress (blue), blocked, human waiting, planned and abandoned. Ticket group bars on the timeline take the stage colour, and the label after the bar names the stage.
- **Step chip**: each ticket row shows which step is running now: `CODER`, `APPROVER R2`, `FIXER R2`, `CLICK TEST`, then `MERGING` once approved and `MERGED` once landed. The round counts fixers: the approver stays with a pull request across rounds, so after fixer round 1 it is judging round 2. A ticket with nothing running shows no chip.
- **Ticket grouping**: each subagent's ticket comes from `state.json`, then its ledger row, then a ticket or pull request named in its task ("Fixer for PR 33" maps through each ticket's `pr` in `state.json`), then the ticket its brief opens with, then its parent's ticket. CI agents for pull requests with no ticket share a "CI work with no ticket" group. Merge agents get the role merger, and "Merge main into PR …" agents get update branch. Planning agents and anything else get their own groups. Jira sync agents are left out of the page.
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
| Epic state and cost ledger | `~/.claude/epic-delivery/<epic>/state.json` and `ledger.jsonl` |
| Archived flag and session titles | `~/Library/Application Support/Claude/claude-code-sessions/` |
| Decision log | `<project>/evidence/decision-log.jsonl` |

The viewer only reads these files. The app's session files are not a documented format: if an update changes them, archived sessions show as "turn ended" instead.

## Limits

- It cannot tell a permission prompt from a slow command while the tool call is still inside its expected time.
- Transcript token totals count every API call, including repeated cache reads, so they are larger than the ledger's figures. The ledger is the measured cost.
