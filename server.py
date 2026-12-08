#!/usr/bin/env python3
"""Live viewer for Claude Code sessions and their subagents.

  python3 server.py [--port 4317] [--project aw-cadence]

Reads ~/.claude/projects on every request, so new sessions and subagents
appear without a restart. Binds to 127.0.0.1 only.
"""
import argparse, json, os, re, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path.home() / ".claude" / "projects"
EPICS = Path.home() / ".claude" / "epic-delivery"
APP_SESSIONS = Path.home() / "Library" / "Application Support" / "Claude" / "claude-code-sessions"
HERE = Path(__file__).resolve().parent
RESOLVED_FILE = HERE / "data" / "resolved.json"
RESOLVE_KEY = re.compile(r"^(agent|session|group):[A-Za-z0-9_.-]{1,80}$")
_resolved_lock = threading.Lock()
MODEL_STALL_S = 600
DEFAULT_TOOL_LIMIT_S = 300
ASKS_USER = {"AskUserQuestion", "ExitPlanMode"}
SPAWNS_AGENT = {"Agent", "Task"}

_cache = {}


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def scan_transcript(path):
    """Summarise one .jsonl transcript. Cached by (mtime, size) because the files reach several MB."""
    st = path.stat()
    key = (str(path), st.st_mtime, st.st_size)
    hit = _cache.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    first = last = None
    usage_by_req = {}
    models = {}
    tool_use_ids = set()
    last_tool = None
    cwd = None
    prompt = None
    open_tools = {}
    last_kind, last_at = None, None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            ts = parse_ts(rec.get("timestamp", "")) if rec.get("timestamp") else None
            if ts:
                first = ts if first is None else min(first, ts)
                last = ts if last is None else max(last, ts)
            cwd = cwd or rec.get("cwd")
            t = rec.get("type")
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else None
            if t == "api-request":
                open_tools.clear()
                last_kind, last_at = "model", ts or last_at
            if t == "user" and msg:
                c = msg.get("content")
                texts = [c] if isinstance(c, str) else [b.get("text", "") for b in c or []
                                                         if isinstance(b, dict) and b.get("type") == "text"]
                results = [b.get("tool_use_id") for b in (c if isinstance(c, list) else [])
                           if isinstance(b, dict) and b.get("type") == "tool_result"]
                if prompt is None and texts:
                    prompt = texts[0]
                for rid in results:
                    open_tools.pop(rid, None)
                if any(x.startswith("[Request interrupted") for x in texts):
                    open_tools.clear()
                    last_kind, last_at = "interrupted", ts or last_at
                elif results or texts:
                    if texts and not results:
                        open_tools.clear()
                    last_kind, last_at = "model", ts or last_at
            if t == "assistant" and msg:
                m = msg.get("model")
                if m and not m.startswith("<"):
                    models[m] = models.get(m, 0) + 1
                u = msg.get("usage")
                # One API response is written as several lines that repeat the same usage, so keep one per request.
                if u:
                    usage_by_req[rec.get("requestId") or rec.get("uuid")] = u
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        tool_use_ids.add(b.get("id"))
                        inp = b.get("input") or {}
                        last_tool = {"name": b.get("name"), "at": ts,
                                     "summary": tool_summary(b.get("name"), inp)}
                        open_tools[b.get("id")] = {"id": b.get("id"), "name": b.get("name"), "at": ts,
                                                   "limit": tool_limit(b.get("name"), inp),
                                                   "summary": last_tool["summary"]}
                stop = msg.get("stop_reason")
                if stop == "end_turn":
                    open_tools.clear()
                    last_kind, last_at = "turn_end", ts or last_at
                elif stop == "tool_use" and open_tools:
                    last_kind, last_at = "tool", ts or last_at
                else:
                    last_kind, last_at = "model", ts or last_at
    tin = tout = tcache = 0
    for u in usage_by_req.values():
        tin += u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
        tcache += u.get("cache_read_input_tokens", 0)
        tout += u.get("output_tokens", 0)
    out = {
        "start": first, "end": last, "mtime": st.st_mtime,
        "tokens": {"input": tin, "cache_read": tcache, "output": tout, "total": tin + tcache + tout},
        "requests": len(usage_by_req),
        "model": max(models, key=models.get) if models else None,
        "tool_use_ids": tool_use_ids, "last_tool": last_tool, "cwd": cwd,
        "prompt": (prompt or "")[:400],
        "activity": {"kind": "tool" if open_tools else last_kind, "at": last_at,
                     "open": sorted(open_tools.values(), key=lambda x: x["at"] or 0)},
    }
    _cache[str(path)] = (key, out)
    return out


def tool_limit(name, inp):
    """How long a tool call may stay open before the viewer calls it 'waiting'."""
    if name == "Bash":
        if inp.get("run_in_background"):
            return 60
        return (inp.get("timeout") or 120000) / 1000 + 60
    if name in SPAWNS_AGENT:
        return 120
    return DEFAULT_TOOL_LIMIT_S


def classify(act, finished, now, running_spawns, agents_by_spawn, running_children):
    """Return (status, since, reason) for a session or subagent from its transcript's last state."""
    if finished:
        return "done", act.get("at"), "Finished and handed back its result."
    kind, at = act.get("kind"), act.get("at")
    age = now - at if at else None
    if kind is None:
        return "turn_ended", None, "No messages yet."
    if kind == "turn_end" and running_children:
        names = ", ".join(c["description"] for c in running_children)
        return "waiting_subagent", at, (f"Ended its turn and is waiting for {len(running_children)} background "
                                        f"subagent(s) to report back: {names}.")
    if kind == "turn_end":
        return "turn_ended", at, "Ended its turn. A session in this state is waiting for your next message."
    if kind == "interrupted":
        return "stopped", at, "Interrupted by the user."
    if kind == "tool":
        tool = act["open"][0]
        tage = now - tool["at"] if tool["at"] else 0
        if tool["name"] in ASKS_USER:
            return "waiting_you", tool["at"], f"Asked you a question ({tool['name']}) and is waiting for the answer."
        if tool["id"] in running_spawns:
            child = agents_by_spawn.get(tool["id"])
            return "waiting_subagent", tool["at"], f"Waiting for its subagent: {child['description'] if child else tool['id']}."
        if tage < tool["limit"]:
            return "in_tool", tool["at"], f"Running {tool['name']}: {tool['summary']}"
        return "waiting", tool["at"], (f"{tool['name']} has been open longer than expected "
                                       f"({int(tool['limit'])}s). Probably a permission prompt or a stuck command. "
                                       f"{tool['summary']}")
    if age is not None and age >= MODEL_STALL_S:
        return "stopped", at, "No writes since the last model call. The process probably stopped or was closed."
    return "running", at, "The model is replying."


def tool_summary(name, inp):
    for k in ("description", "command", "file_path", "pattern", "query", "url", "prompt"):
        v = inp.get(k)
        if isinstance(v, str) and v:
            return v[:160]
    return ""


_app_cache = {}


def app_sessions():
    """Map transcript id -> the desktop app's record of that session (archived flag, title).

    These are the app's internal files, not a documented format. Anything missing just means
    the viewer cannot tell, so callers fall back to the transcript alone.
    """
    out = {}
    if not APP_SESSIONS.is_dir():
        return out
    for f in APP_SESSIONS.glob("*/*/local_*.json"):
        try:
            st = f.stat()
        except OSError:
            continue
        hit = _app_cache.get(f)
        if not hit or hit[0] != st.st_mtime:
            d = read_json(f)
            rec = {"archived": d.get("isArchived") is True, "title": d.get("title"),
                   "app_id": d.get("sessionId"), "ids": {d.get("cliSessionId"), d.get("lastAssistantCliSessionId")}}
            hit = (st.st_mtime, rec)
            _app_cache[f] = hit
        for i in hit[1]["ids"]:
            if i:
                out[i] = hit[1]
    return out


def read_json(p):
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def list_projects():
    out = []
    for d in ROOT.iterdir():
        if not d.is_dir():
            continue
        # Windows can fail to stat very long paths (some scratch-workspace folders), and
        # transcripts can vanish mid-scan; skip those files rather than fail the whole list.
        mtimes = []
        for p in d.glob("*.jsonl"):
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                continue
        if not mtimes:
            continue
        out.append({"id": d.name, "label": label_of(d.name), "sessions": len(mtimes),
                    "subagents": sum(1 for _ in d.glob("*/subagents/*.meta.json")),
                    "updated": max(mtimes)})
    out.sort(key=lambda x: -x["updated"])
    return out


def label_of(folder):
    home = str(Path.home()).replace("/", "-").replace(".", "-")
    return folder[len(home) + 1:] if folder.startswith(home + "-") else folder


def project_data(project_id):
    pdir = ROOT / project_id
    if not pdir.is_dir() or pdir.parent != ROOT:
        return {"error": "unknown project"}
    now = time.time()
    app = app_sessions()
    sessions, agents = [], []
    cwd = None
    for sp in pdir.glob("*.jsonl"):
        sid = sp.stem
        released = read_json(pdir / f"{sid}.desktop-released.json")
        if isinstance(released, dict) and released.get("reason") == "delete":
            continue
        s = scan_transcript(sp)
        cwd = cwd or s["cwd"]
        title = read_json(pdir / sid / "custom-title.json")
        title = title.get("title") or title.get("customTitle") if isinstance(title, dict) else None
        sessions.append({
            "app": app.get(sid),
            "id": sid, "title": title or (app.get(sid) or {}).get("title") or (s["prompt"].strip().splitlines() or [sid[:8]])[0][:120],
            "start": s["start"], "end": s["end"], "tokens": s["tokens"], "model": s["model"],
            "last_tool": s["last_tool"], "_tools": s["tool_use_ids"],
            "_act": s["activity"], "_finished": False,
        })
        for mp in (pdir / sid / "subagents").glob("*.meta.json"):
            aid = mp.name[: -len(".meta.json")]
            meta = read_json(mp)
            tp = mp.with_name(aid + ".jsonl")
            a = scan_transcript(tp) if tp.exists() else {"start": None, "end": None, "mtime": mp.stat().st_mtime,
                                                         "tokens": {"total": 0, "output": 0, "input": 0, "cache_read": 0},
                                                         "requests": 0, "model": None, "tool_use_ids": set(),
                                                         "last_tool": None, "prompt": "",
                                                         "activity": {"kind": None, "at": None, "open": []}}
            agents.append({
                "id": aid, "session": sid, "description": meta.get("description") or aid,
                "type": meta.get("agentType"), "model": a["model"] or meta.get("model"),
                "model_alias": meta.get("model"), "effort": meta.get("effort"),
                "depth": meta.get("spawnDepth", 1), "background": meta.get("requestShape") == "background",
                "start": a["start"], "end": a["end"], "tokens": a["tokens"], "requests": a["requests"],
                "last_tool": a["last_tool"], "prompt": a["prompt"],
                "_spawn": meta.get("toolUseId"), "_tools": a["tool_use_ids"],
                "_act": a["activity"], "_finished": bool(meta.get("finished")),
            })
    owners = {}
    for s in sessions:
        for t in s["_tools"]:
            owners[t] = s["id"]
    for a in agents:
        for t in a["_tools"]:
            owners[t] = a["id"]
    for a in agents:
        a["parent"] = owners.get(a["_spawn"], a["session"])
    agents_by_spawn = {a["_spawn"]: a for a in agents if a["_spawn"]}
    running_spawns = {a["_spawn"] for a in agents if a["_spawn"] and not a["_finished"]}
    running_children = {}
    for a in agents:
        if not a["_finished"]:
            running_children.setdefault(a["parent"], []).append(a)
    for x in sessions + agents:
        x["status"], x["since"], x["reason"] = classify(x.pop("_act"), x.pop("_finished"), now, running_spawns,
                                                        agents_by_spawn, running_children.get(x["id"], []))
    for s in sessions:
        rec = s.pop("app")
        s["archived"] = bool(rec and rec["archived"])
        s["app_id"] = rec["app_id"] if rec else None
        if s["archived"]:
            s["reason"] = f"Archived in the app. Last state from its transcript: {s['status'].replace('_', ' ')}."
            s["status"] = "closed"
            s["since"] = s["end"]
    for a in agents:
        a.pop("_spawn")
        a.pop("_tools")
    for s in sessions:
        s.pop("_tools")
    sessions.sort(key=lambda s: s["start"] or 0)
    agents.sort(key=lambda a: a["start"] or 0)
    decisions = []
    if cwd:
        dl = Path(cwd) / "evidence" / "decision-log.jsonl"
        if dl.exists():
            for line in dl.read_text(errors="replace").splitlines():
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                decisions.append({"at": parse_ts(r.get("at", "")), "kind": r.get("kind"), "by": r.get("by"),
                                  "role": r.get("role"), "what": r.get("what"), "ref": r.get("ref")})
    epics = [attach_epic(e, agents, decisions) for e in epics_for(cwd)]
    agents = [a for a in agents if (a.get("group") or {}).get("key") != "SYNC"]
    resolved = effective_resolved(load_resolved().get(project_id, {}), agents, epics)
    return {"project": project_id, "cwd": cwd, "now": now, "sessions": sessions,
            "agents": agents, "decisions": decisions, "epics": epics, "resolved": resolved}


def effective_resolved(saved, agents, epics):
    """Saved choices plus agents of merged tickets.

    A ticket counts as merged when it has landed, or is done with no pull request. An approved
    ticket still waiting on its merge stays open. Only agents that started before the
    merge are resolved, so later work on the same ticket still shows. An agent the user put back
    is stored as unresolved and wins over the merge.
    """
    out = {k: v for k, v in saved.items() if not v.get("unresolved")}
    merged = {}
    for e in epics:
        for t in e["tickets"]:
            if t.get("stage") in ("merged", "done") and t.get("key"):
                merged[t["key"]] = t.get("merged_at")
    for a in agents:
        key = (a.get("group") or {}).get("key")
        if key not in merged or f"agent:{a['id']}" in saved:
            continue
        at = merged[key]
        if at and a["start"] and a["start"] > at:
            continue
        out[f"agent:{a['id']}"] = {"at": at or a["end"], "auto": "merged"}
    return out


def load_resolved():
    data = read_json(RESOLVED_FILE)
    return data if isinstance(data, dict) else {}


def set_resolved(project_id, key, resolved):
    with _resolved_lock:
        data = load_resolved()
        items = data.setdefault(project_id, {})
        items[key] = {"at": time.time()} if resolved else {"at": time.time(), "unresolved": True}
        RESOLVED_FILE.parent.mkdir(exist_ok=True)
        tmp = RESOLVED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(RESOLVED_FILE)
        return items


def epics_for(cwd):
    if not cwd or not EPICS.is_dir():
        return []
    out = []
    for d in sorted(EPICS.iterdir()):
        st = read_json(d / "state.json")
        if not isinstance(st, dict) or st.get("main_checkout") != cwd:
            continue
        rows = []
        lp = d / "ledger.jsonl"
        if lp.exists():
            for line in lp.read_text(errors="replace").splitlines():
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
        out.append({"dir": d, "state": st, "rows": rows})
    return out


def family(model):
    m = (model or "").lower()
    return next((f for f in ("opus", "sonnet", "haiku", "fable") if f in m), m)


def assign_groups(agents, tickets):
    """Give every subagent the ticket it works for, so the page can group by ticket.

    Sources, strongest first: state.json's agent list, the matched ledger row, the ticket or pull
    request named in its task description, the ticket its brief opens with, then its parent's
    ticket (a click tester started by a coder works for the coder's ticket). Descriptions name
    pull requests ("Fixer for PR 33 round 1"), whose numbers do not follow ticket keys, so they map
    through state.json's pr field. CI agents for pull requests with no ticket share a CI group.
    """
    by_key = {t["key"]: t for t in tickets if t.get("key")}
    by_pr = {t["pr"]: t["key"] for t in tickets if t.get("pr") and t.get("key")}
    by_id = {t["id"]: t for t in tickets if t.get("id")}
    ids = sorted(by_id, key=len, reverse=True)
    id_re = re.compile(r"\b(" + "|".join(re.escape(i) for i in ids) + r")\b") if ids else None

    def from_text(text):
        found = {k for k in re.findall(r"\bAW-\d+\b", text or "") if k in by_key}
        if id_re:
            found |= {by_id[i]["key"] for i in id_re.findall(text or "")}
        return found.pop() if len(found) == 1 else None

    def from_pr(text):
        found = {by_pr[int(n)] for n in APPROVAL_PR.findall(text or "") if int(n) in by_pr}
        return found.pop() if len(found) == 1 else None

    def from_brief(text):
        head = (text or "")[:400]
        key = from_text(head) or from_pr(head)
        if key:
            return key
        first = re.search(r"\bAW-\d+\b", head)
        return first.group(0) if first and first.group(0) in by_key else None

    agent_by_id = {a["id"]: a for a in agents}

    def resolve(a, seen=()):
        if a["ticket"]:
            return a["ticket"]["ticket"], a["ticket"]["role"]
        if a["ledger"]:
            return a["ledger"]["ticket"], a["ledger"]["role"]
        key = from_text(a["description"]) or from_pr(a["description"]) or from_brief(a.get("prompt"))
        if key:
            return key, None
        parent = agent_by_id.get(a["parent"])
        if parent and parent["id"] not in seen:
            key, _ = resolve(parent, seen + (a["id"],))
            return key, None
        return None, None

    roles = {"coder": "coder", "approver": "approver", "reviewer": "reviewer", "fixer": "fixer",
             "click-test": "click test", "jira": "jira"}
    for a in agents:
        desc = (a["description"] or "").lower()
        if desc.startswith("jira sync"):
            key, role = "SYNC", "jira"
        else:
            key, role = resolve(a)
            if not key and re.match(r"(ci agent|approver for ci|fixer for ci)\b", desc):
                key = "CI"
            if key and key not in by_key and key.upper().startswith("CI"):
                key = "CI"
        role = role or roles.get(desc.split(" ")[0] if desc else "")
        if not role and desc.startswith("ci agent"):
            role = "ci"
        if desc.startswith("merge main into"):
            role = "update branch"
        elif desc.startswith("merge"):
            role = "merger"
        a["group"] = {"key": key, "role": role} if key else None


APPROVAL_PR = re.compile(r"\b(?:pull request|PR)\s+(\d+)", re.I)
APPROVAL_KEY = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")


def approvals_from(decisions):
    """Ticket keys and pull request numbers the operator approved for merging, from the decision log.

    The orchestrator logs each chat approval as a human decision but does not always write
    approved_head into state.json. Wording varies, so match per clause: "Approve merging AW-687
    (PR 27); hold AW-680" approves AW-687 only.
    """
    keys, prs = set(), set()
    for e in decisions:
        if e.get("by") != "human":
            continue
        for clause in re.split(r"[;.]\s", e.get("what") or ""):
            if re.search(r"\bapprov", clause, re.I) and re.search(r"\bmerg", clause, re.I):
                keys.update(APPROVAL_KEY.findall(clause))
                prs.update(int(n) for n in APPROVAL_PR.findall(clause))
    return keys, prs


def ticket_stage(t, approvals=(set(), set())):
    """The ticket's place in the merge flow, finer than state.json's status.

    state.json marks a merged ticket done but only sometimes sets merged_at, so a done ticket with
    a pull request counts as merged. An approval sits between review and merge while the
    orchestrator re-runs the merge gate.
    """
    status = t.get("status") or "planned"
    if t.get("merged_at") or t.get("merged_as") or (status == "done" and (t.get("pr") or t.get("pr_url"))):
        return "merged"
    if status == "done":
        return "done"
    keys, prs = approvals
    if t.get("approved_head") or t.get("key") in keys or t.get("pr") in prs:
        return "waiting_merge"
    return status


def attach_epic(epic, agents, decisions=()):
    """Join ledger rows to subagents.

    Ledger rows carry no agent id. state.json names the agent behind each ticket role, and the
    ledger's ms is the agent's own run time, so match on ticket, role and model first, then on
    the closest run time. A row with no close match stays unmatched rather than guessing.
    """
    st = epic["state"]
    by_agent = {}
    tickets = []
    approvals = approvals_from(decisions)
    for t in st.get("tickets") or []:
        tickets.append({"id": t.get("id"), "key": t.get("key"), "summary": t.get("summary"),
                        "status": t.get("status"), "stage": ticket_stage(t, approvals), "kind": t.get("kind"), "branch": t.get("branch"),
                        "pr": t.get("pr"), "pr_url": t.get("pr_url"), "review_rounds": t.get("review_rounds"),
                        "merged_at": parse_ts(t.get("merged_at") or "")})
        for ag in t.get("agents") or []:
            if ag.get("id"):
                by_agent[ag["id"]] = {"ticket": t.get("key"), "ticket_id": t.get("id"), "role": ag.get("role")}
    for a in agents:
        a["ticket"] = by_agent.get(a["id"].removeprefix("agent-"))
        a["ledger"] = None
    taken = set()
    rows = []
    for i, r in enumerate(epic["rows"]):
        best, best_gap = None, None
        for a in agents:
            if a["id"] in taken or not a["start"] or not a["end"] or family(a["model"]) != family(r.get("model")):
                continue
            link = a["ticket"]
            if link and (link["ticket"] != r.get("ticket") or link["role"] != r.get("role")):
                continue
            if not link and r.get("ticket") not in ("PLAN", None) and r.get("role") not in ("jira", "other"):
                continue
            at = parse_ts(r.get("at", "")) or 0
            if at and at < a["end"] - 60:
                continue
            gap = abs((a["end"] - a["start"]) - r.get("ms", 0) / 1000)
            if gap <= max(30, 0.1 * r.get("ms", 0) / 1000) and (best_gap is None or gap < best_gap):
                best, best_gap = a, gap
        row = {"at": parse_ts(r.get("at", "")), "ticket": r.get("ticket"), "role": r.get("role"),
               "model": r.get("model"), "tokens": r.get("tokens", 0), "ms": r.get("ms", 0),
               "round": r.get("round", 0), "agent": best["id"] if best else None}
        if best:
            taken.add(best["id"])
            best["ledger"] = row
        rows.append(row)
    assign_groups(agents, tickets)
    orchestrators = {a["session"] for a in agents if a["ticket"] or a["ledger"]}
    for a in agents:
        a["unlogged"] = (a["status"] == "done" and a["ledger"] is None
                         and a["parent"] == a["session"] and a["session"] in orchestrators)
    return {"epic": st.get("epic") or epic["dir"].name, "phase": st.get("phase"),
            "delivery_started_at": parse_ts(st.get("delivery_started_at") or ""),
            "concurrency": st.get("concurrency"), "tickets": tickets, "ledger": rows,
            "path": str(epic["dir"] / "ledger.jsonl")}


class Handler(BaseHTTPRequestHandler):
    default_project = None

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/":
                return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/projects":
                return self.send(200, json.dumps({"projects": list_projects(),
                                                  "default": self.default_project}), "application/json")
            if u.path == "/api/data":
                pid = (q.get("project") or [self.default_project])[0]
                return self.send(200, json.dumps(project_data(pid)), "application/json")
            self.send(404, "not found", "text/plain")
        except Exception as e:
            self.send(500, json.dumps({"error": str(e)}), "application/json")


    def do_POST(self):
        u = urlparse(self.path)
        # The page and the API share one origin; refusing other origins and non-JSON bodies stops
        # another site in the browser from changing what is resolved.
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self.send(403, json.dumps({"error": "cross-origin request refused"}), "application/json")
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send(415, json.dumps({"error": "send JSON"}), "application/json")
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10000)) or b"{}")
        except Exception:
            return self.send(400, json.dumps({"error": "bad JSON"}), "application/json")
        if u.path != "/api/resolve":
            return self.send(404, json.dumps({"error": "not found"}), "application/json")
        pid, keys = body.get("project"), body.get("keys") or [body.get("key")]
        if not pid or not (ROOT / pid).is_dir() or (ROOT / pid).parent != ROOT:
            return self.send(400, json.dumps({"error": "unknown project"}), "application/json")
        if not keys or not all(isinstance(k, str) and RESOLVE_KEY.match(k) for k in keys):
            return self.send(400, json.dumps({"error": "bad key"}), "application/json")
        items = None
        for k in keys:
            items = set_resolved(pid, k, bool(body.get("resolved", True)))
        self.send(200, json.dumps({"resolved": items}), "application/json")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=4317)
    ap.add_argument("--project", default="aw-cadence",
                    help="substring of the ~/.claude/projects folder to open first")
    a = ap.parse_args()
    match = [p["id"] for p in list_projects() if p["id"].endswith(a.project)] or \
            [p["id"] for p in list_projects() if a.project in p["id"]]
    Handler.default_project = match[0] if match else None
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"Subagent viewer on http://127.0.0.1:{a.port}  (project: {Handler.default_project})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
