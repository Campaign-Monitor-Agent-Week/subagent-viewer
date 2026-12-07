#!/usr/bin/env python3
"""Live viewer for Claude Code sessions and their subagents.

  python3 server.py [--port 4317] [--project aw-cadence] [--hosts auto]

Reads ~/.claude/projects on every request, so new sessions and subagents
appear without a restart. Binds to 127.0.0.1 only.
"""
import argparse, fnmatch, glob, json, os, re, subprocess, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

CLAUDE_DIR = Path.home() / ".claude"
APP_SESSIONS = Path.home() / "Library" / "Application Support" / "Claude" / "claude-code-sessions"
HOSTS_DIR = Path.home() / "claude-host-history"
SSH_CONFIG = Path.home() / ".ssh" / "config"
LOCAL_HOST = "laptop"
ALL_PROJECTS = "all"
HOST_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
TICKET_KEY = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
RSYNC_OK = {0, 23, 24}
OFFLINE_RETRY_S = 30
HERE = Path(__file__).resolve().parent
RESOLVED_FILE = HERE / "data" / "resolved.json"
RESOLVE_KEY = re.compile(r"^(agent|session|group):[A-Za-z0-9_.-]{1,80}$")
_resolved_lock = threading.Lock()
MODEL_STALL_S = 600
DEFAULT_TOOL_LIMIT_S = 300
ASKS_USER = {"AskUserQuestion", "ExitPlanMode"}
SPAWNS_AGENT = {"Agent", "Task"}

_cache = {}
ALL_HOURS = 24


class HostSync:
    def __init__(self, host, dest, every=10, timeout=300, run=subprocess.run, clock=time.time):
        if not HOST_NAME.match(host or ""):
            raise ValueError(f"not an SSH host alias: {host!r}")
        self.host, self.dest, self.every, self.timeout = host, Path(dest), every, timeout
        self._run, self._clock = run, clock
        self.state, self.last_ok, self.last_try, self.error = "connecting", None, None, None
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def command(self):
        return ["rsync", "-az", "--timeout=30", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=8",
                "--include=/projects/***", "--include=/epic-delivery/***", "--exclude=*",
                f"{self.host}:.claude/", f"{self.dest}/"]

    def once(self):
        self.dest.mkdir(parents=True, exist_ok=True)
        try:
            r = self._run(self.command(), capture_output=True, text=True, timeout=self.timeout)
            ok = r.returncode in RSYNC_OK
            err = None if ok else (last_line(r.stderr) or f"rsync exited with code {r.returncode}")
        except subprocess.TimeoutExpired:
            ok, err = False, f"No answer within {self.timeout} s."
        except OSError as e:
            ok, err = False, str(e)
        with self._lock:
            self.last_try = self._clock()
            if ok:
                self.state, self.last_ok, self.error = "online", self.last_try, None
            else:
                self.state, self.error = "offline", err
        return ok

    def status(self):
        with self._lock:
            return {"state": self.state, "last_ok": self.last_ok, "last_try": self.last_try, "error": self.error}

    def loop(self):
        while not self._stop.is_set():
            self.once()
            self._stop.wait(self.every if self.state == "online" else max(self.every, OFFLINE_RETRY_S))

    def start(self):
        threading.Thread(target=self.loop, name=f"sync-{self.host}", daemon=True).start()

    def stop(self):
        self._stop.set()


def last_line(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    return lines[-1][:300] if lines else None


class Source:
    def __init__(self, host, claude_dir, app_sessions=None, sync=None, remote=None):
        self.host = host
        self.projects = Path(claude_dir) / "projects"
        self.epics = Path(claude_dir) / "epic-delivery"
        self.app_sessions = app_sessions
        self.sync = sync
        self.remote = sync is not None if remote is None else remote

    def project_id(self, folder):
        return f"{self.host}:{folder}" if self.remote else folder

    def status(self):
        if self.sync:
            return {"name": self.host, "remote": True, **self.sync.status()}
        state = "online" if self.remote else "local"
        return {"name": self.host, "remote": self.remote, "state": state, "last_ok": None,
                "last_try": None, "error": None}


SOURCES = [Source(LOCAL_HOST, CLAUDE_DIR, APP_SESSIONS)]


def ssh_aliases(config=None, pattern="claude-host-*"):
    found = []

    def read(path, depth):
        if depth > 5:
            return
        try:
            lines = Path(path).read_text(errors="replace").splitlines()
        except OSError:
            return
        for line in lines:
            parts = line.strip().replace("=", " ", 1).split(None, 1)
            if len(parts) < 2 or parts[0].startswith("#"):
                continue
            key, value = parts[0].lower(), parts[1]
            if key == "include":
                for pat in value.split():
                    pat = os.path.expanduser(pat)
                    if not os.path.isabs(pat):
                        pat = str(config.parent / pat)
                    for f in sorted(glob.glob(pat)):
                        read(f, depth + 1)
            elif key == "host":
                for name in value.split():
                    if (fnmatch.fnmatch(name, pattern) and not set("*?!") & set(name)
                            and HOST_NAME.match(name) and name not in found):
                        found.append(name)

    config = Path(config or SSH_CONFIG)
    read(config, 0)
    return found


def mtime(p):
    try:
        return p.stat().st_mtime
    except OSError:
        return 0


def session_last_write(pdir, sid):
    paths = [pdir / f"{sid}.jsonl", *(pdir / sid / "subagents").glob("*.jsonl")]
    return max(mtime(x) for x in paths)


def folder_last_write(pdir):
    paths = [*pdir.glob("*.jsonl"), *pdir.glob("*/subagents/*.jsonl")]
    return max((mtime(x) for x in paths), default=0)


def find_project(pid):
    if not isinstance(pid, str) or not pid:
        return None
    host, sep, folder = pid.partition(":")
    if not sep:
        host, folder = LOCAL_HOST, pid
    if not folder or "/" in folder or "\\" in folder or folder in (".", ".."):
        return None
    for s in SOURCES:
        if s.host == host and s.remote == bool(sep):
            d = s.projects / folder
            if d.parent == s.projects and d.is_dir():
                return s, d
    return None


def project_dirs(pid, cutoff):
    if pid == ALL_PROJECTS:
        out = []
        for s in SOURCES:
            if s.projects.is_dir():
                out.extend((s, d) for d in sorted(s.projects.iterdir())
                           if d.is_dir() and folder_last_write(d) >= cutoff)
        return out
    hit = find_project(pid)
    return [hit] if hit else None


def ticket_key(cwd, title):
    for text in (Path(cwd).name if cwd else "", title or ""):
        keys = set(TICKET_KEY.findall(text))
        if len(keys) == 1:
            return keys.pop()
    return None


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
                if rec.get("isCompactSummary") or (texts and not results and all(is_local_command(x) for x in texts)):
                    continue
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


LOCAL_COMMAND_TAGS = ("<local-command-", "<command-name>", "<command-message>", "<command-args>")


def is_local_command(text):
    return isinstance(text, str) and text.lstrip().startswith(LOCAL_COMMAND_TAGS)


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


def app_sessions(root=APP_SESSIONS):
    """Map transcript id -> the desktop app's record of that session (archived flag, title).

    These are the app's internal files, not a documented format. Anything missing just means
    the viewer cannot tell, so callers fall back to the transcript alone.
    """
    out = {}
    if not root or not root.is_dir():
        return out
    for f in root.glob("*/*/local_*.json"):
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
    for s in SOURCES:
        if not s.projects.is_dir():
            continue
        for d in s.projects.iterdir():
            if not d.is_dir():
                continue
            sessions = list(d.glob("*.jsonl"))
            if not sessions:
                continue
            out.append({"id": s.project_id(d.name), "host": s.host, "label": label_of(d.name, s.remote),
                        "sessions": len(sessions),
                        "subagents": sum(1 for _ in d.glob("*/subagents/*.meta.json")),
                        "updated": max(mtime(p) for p in sessions)})
    out.sort(key=lambda x: -x["updated"])
    return out


def label_of(folder, remote=False):
    if remote:
        return re.sub(r"^-(home|Users)-[^-]+-", "", folder)
    home = str(Path.home()).replace("/", "-").replace(".", "-")
    return folder[len(home) + 1:] if folder.startswith(home + "-") else folder


def hosts_status():
    return [s.status() for s in SOURCES]


EMPTY_SCAN = {"start": None, "end": None, "tokens": {"total": 0, "output": 0, "input": 0, "cache_read": 0},
              "requests": 0, "model": None, "tool_use_ids": set(), "last_tool": None, "prompt": "",
              "activity": {"kind": None, "at": None, "open": []}}


def collect(source, pdir, app, sessions, agents, cwds, cutoff):
    pid = source.project_id(pdir.name)
    for sp in pdir.glob("*.jsonl"):
        sid = sp.stem
        released = read_json(pdir / f"{sid}.desktop-released.json")
        if isinstance(released, dict) and released.get("reason") == "delete":
            continue
        if cutoff and session_last_write(pdir, sid) < cutoff:
            continue
        try:
            s = scan_transcript(sp)
        except OSError:
            continue
        if s["cwd"] and (source, s["cwd"]) not in cwds:
            cwds.append((source, s["cwd"]))
        title = read_json(pdir / sid / "custom-title.json")
        title = title.get("title") or title.get("customTitle") if isinstance(title, dict) else None
        named = title or (app.get(sid) or {}).get("title")
        sessions.append({
            "app": app.get(sid),
            "id": sid, "title": named or (s["prompt"].strip().splitlines() or [sid[:8]])[0][:120],
            "host": source.host, "project": pid, "workdir": Path(s["cwd"]).name if s["cwd"] else None,
            "ticket_key": ticket_key(s["cwd"], named),
            "start": s["start"], "end": s["end"], "tokens": s["tokens"], "model": s["model"],
            "last_tool": s["last_tool"], "_tools": s["tool_use_ids"],
            "_act": s["activity"], "_finished": False,
        })
        for mp in (pdir / sid / "subagents").glob("*.meta.json"):
            aid = mp.name[: -len(".meta.json")]
            meta = read_json(mp)
            tp = mp.with_name(aid + ".jsonl")
            try:
                a = scan_transcript(tp) if tp.exists() else EMPTY_SCAN
            except OSError:
                a = EMPTY_SCAN
            agents.append({
                "id": aid, "session": sid, "host": source.host, "description": meta.get("description") or aid,
                "type": meta.get("agentType"), "model": a["model"] or meta.get("model"),
                "model_alias": meta.get("model"), "effort": meta.get("effort"),
                "depth": meta.get("spawnDepth", 1), "background": meta.get("requestShape") == "background",
                "start": a["start"], "end": a["end"], "tokens": a["tokens"], "requests": a["requests"],
                "last_tool": a["last_tool"], "prompt": a["prompt"],
                "_spawn": meta.get("toolUseId"), "_tools": a["tool_use_ids"],
                "_act": a["activity"], "_finished": bool(meta.get("finished")),
            })


def project_data(project_id, all_hours=None):
    now = time.time()
    cutoff = now - (all_hours or ALL_HOURS) * 3600 if project_id == ALL_PROJECTS else 0
    dirs = project_dirs(project_id, cutoff)
    if dirs is None:
        return {"error": "unknown project"}
    sessions, agents, cwds, apps = [], [], [], {}
    for source, pdir in dirs:
        key = str(source.app_sessions)
        if key not in apps:
            apps[key] = app_sessions(source.app_sessions) if source.app_sessions else {}
        collect(source, pdir, apps[key], sessions, agents, cwds, cutoff)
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
    decisions, logs, found = [], set(), {}
    for source, cwd in cwds:
        dl = Path(cwd) / "evidence" / "decision-log.jsonl"
        if source.remote or dl in logs or not dl.exists():
            continue
        logs.add(dl)
        for line in dl.read_text(errors="replace").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            decisions.append({"at": parse_ts(r.get("at", "")), "kind": r.get("kind"), "by": r.get("by"),
                              "role": r.get("role"), "what": r.get("what"), "ref": r.get("ref")})
    decisions.sort(key=lambda e: e["at"] or 0)
    for source, cwd in cwds:
        for e in epics_for(source, cwd):
            found.setdefault(str(e["dir"]), e)
    epics = [attach_epic(e, agents) for e in found.values()]
    by_session = {s["id"]: s for s in sessions}
    for a in agents:
        key = (by_session.get(a["session"]) or {}).get("ticket_key")
        if not a.get("group") and key:
            a["group"] = {"key": key, "role": None}
    agents = [a for a in agents if (a.get("group") or {}).get("key") != "SYNC"]
    resolved = effective_resolved(load_resolved().get(project_id, {}), agents, epics)
    return {"project": project_id, "cwd": cwds[0][1] if cwds else None, "now": now, "sessions": sessions,
            "agents": agents, "decisions": decisions, "epics": epics, "resolved": resolved,
            "hosts": hosts_status()}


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


def epics_for(source, cwd):
    if not cwd or not source.epics.is_dir():
        return []
    out = []
    for d in sorted(source.epics.iterdir()):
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

    Sources, strongest first: state.json's agent list, the matched ledger row, the ticket named
    in its task description, then its parent's ticket (a click tester started by a coder works
    for the coder's ticket). A description that names several tickets stays ungrouped.
    """
    import re
    by_key = {t["key"]: t for t in tickets if t.get("key")}
    by_id = {t["id"]: t for t in tickets if t.get("id")}
    ids = sorted(by_id, key=len, reverse=True)
    id_re = re.compile(r"\b(" + "|".join(re.escape(i) for i in ids) + r")\b") if ids else None

    def from_text(text):
        found = {k for k in re.findall(r"\bAW-\d+\b", text or "") if k in by_key}
        if id_re:
            found |= {by_id[i]["key"] for i in id_re.findall(text or "")}
        return found.pop() if len(found) == 1 else None

    agent_by_id = {a["id"]: a for a in agents}

    def resolve(a, seen=()):
        if a["ticket"]:
            return a["ticket"]["ticket"], a["ticket"]["role"]
        if a["ledger"]:
            return a["ledger"]["ticket"], a["ledger"]["role"]
        key = from_text(a["description"])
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
        role = role or roles.get(desc.split(" ")[0] if desc else "")
        a["group"] = {"key": key, "role": role} if key else None


def ticket_stage(t):
    """The ticket's place in the merge flow, finer than state.json's status.

    epic-delivery records approved_head when the operator approves a pull request and merged_at
    when it lands, so an approved ticket can sit between the two while the merge gate re-runs.
    """
    if t.get("merged_at") or t.get("merged_as"):
        return "merged"
    if t.get("approved_head") and t.get("status") in ("done", "in_review"):
        return "waiting_merge"
    return t.get("status") or "planned"


def attach_epic(epic, agents):
    """Join ledger rows to subagents.

    Ledger rows carry no agent id. state.json names the agent behind each ticket role, and the
    ledger's ms is the agent's own run time, so match on ticket, role and model first, then on
    the closest run time. A row with no close match stays unmatched rather than guessing.
    """
    st = epic["state"]
    by_agent = {}
    tickets = []
    for t in st.get("tickets") or []:
        tickets.append({"id": t.get("id"), "key": t.get("key"), "summary": t.get("summary"),
                        "status": t.get("status"), "stage": ticket_stage(t), "kind": t.get("kind"), "branch": t.get("branch"),
                        "pr_url": t.get("pr_url"), "review_rounds": t.get("review_rounds"),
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
                return self.send(200, json.dumps({"projects": list_projects(), "default": self.default_project,
                                                  "hosts": hosts_status(), "all_hours": ALL_HOURS}),
                                 "application/json")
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
        if pid != ALL_PROJECTS and not find_project(pid):
            return self.send(400, json.dumps({"error": "unknown project"}), "application/json")
        if not keys or not all(isinstance(k, str) and RESOLVE_KEY.match(k) for k in keys):
            return self.send(400, json.dumps({"error": "bad key"}), "application/json")
        items = None
        for k in keys:
            items = set_resolved(pid, k, bool(body.get("resolved", True)))
        self.send(200, json.dumps({"resolved": items}), "application/json")


def parse_hosts(value, pattern, config=None):
    if value == "auto":
        return ssh_aliases(config, pattern)
    if value in ("", "none"):
        return []
    hosts = [h.strip() for h in value.split(",") if h.strip()]
    bad = [h for h in hosts if not HOST_NAME.match(h) or h == LOCAL_HOST]
    if bad:
        raise SystemExit(f"Not an SSH host alias: {', '.join(bad)}")
    return list(dict.fromkeys(hosts))


def add_hosts(hosts, hosts_dir, every):
    for h in hosts:
        sync = HostSync(h, Path(hosts_dir) / h / "claude", every=every)
        SOURCES.append(Source(h, sync.dest, sync=sync))
        sync.start()


def pick_default(project):
    if project == ALL_PROJECTS:
        return ALL_PROJECTS
    ids = [p["id"] for p in list_projects()]
    match = [i for i in ids if i.endswith(project)] or [i for i in ids if project in i]
    return match[0] if match else None


def main():
    global ALL_HOURS
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=4317)
    ap.add_argument("--project", default="aw-cadence",
                    help="substring of the ~/.claude/projects folder to open first, or 'all'")
    ap.add_argument("--hosts", default="auto",
                    help="comma-separated SSH host aliases to read, 'auto' for every alias matching "
                         "--host-pattern in ~/.ssh/config, or 'none' for this computer only")
    ap.add_argument("--host-pattern", default="claude-host-*")
    ap.add_argument("--hosts-dir", default=str(HOSTS_DIR),
                    help="where each host's transcripts are copied, one folder per host")
    ap.add_argument("--sync-every", type=float, default=10, help="seconds between copies from each host")
    ap.add_argument("--all-hours", type=float, default=ALL_HOURS,
                    help="in the 'all' view, show sessions written to in this many hours")
    a = ap.parse_args()
    ALL_HOURS = a.all_hours
    hosts = parse_hosts(a.hosts, a.host_pattern)
    add_hosts(hosts, a.hosts_dir, a.sync_every)
    Handler.default_project = pick_default(a.project)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"Subagent viewer on http://127.0.0.1:{a.port}  (project: {Handler.default_project}; "
          f"hosts: {', '.join([LOCAL_HOST, *hosts])})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
