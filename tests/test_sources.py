import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server

REMOTE_FOLDER = "-home-ubuntu-worktrees-cng-AW-1214-saved-trends-for-you"
LOCAL_FOLDER = "-Users-someone-dev-CollectiveUnconscious"


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def write_session(project_dir, sid, cwd, prompt, at, model="claude-opus-5-5"):
    project_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "user", "timestamp": iso(at), "cwd": cwd, "message": {"role": "user", "content": prompt}},
        {"type": "assistant", "timestamp": iso(at + 5), "cwd": cwd, "requestId": "req-1",
         "message": {"model": model, "stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}],
                     "usage": {"input_tokens": 10, "output_tokens": 5}}},
    ]
    path = project_dir / f"{sid}.jsonl"
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return path


def write_subagent(project_dir, sid, aid, description, at):
    sub = project_dir / sid / "subagents"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / f"{aid}.meta.json").write_text(json.dumps({"description": description, "agentType": "general-purpose",
                                                      "finished": True}))
    lines = [{"type": "user", "timestamp": iso(at), "message": {"role": "user", "content": description}},
             {"type": "assistant", "timestamp": iso(at + 3), "requestId": "r",
              "message": {"model": "claude-sonnet-5-5", "stop_reason": "end_turn", "content": [],
                          "usage": {"input_tokens": 1, "output_tokens": 1}}}]
    (sub / f"{aid}.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def age(path, seconds):
    old = time.time() - seconds
    os.utime(path, (old, old))


class StubSync:
    def __init__(self, state, error=None, last_ok=None):
        self._status = {"state": state, "last_ok": last_ok, "last_try": time.time(), "error": error}

    def status(self):
        return dict(self._status)


class FakeRun:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        r = self.results.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


def done(code, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=code, stdout="", stderr=stderr)


class HostSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self.tmp.name) / "claude-host-1" / "claude"
        self.now = [1000.0]

    def tearDown(self):
        self.tmp.cleanup()

    def sync(self, run):
        return server.HostSync("claude-host-1", self.dest, run=run, clock=lambda: self.now[0], timeout=7)

    def test_starts_as_connecting(self):
        s = self.sync(FakeRun())
        self.assertEqual(s.status(), {"state": "connecting", "last_ok": None, "last_try": None, "error": None})

    def test_command_copies_only_projects_and_epics_without_prompting(self):
        cmd = self.sync(FakeRun()).command()
        self.assertEqual(cmd[0], "rsync")
        self.assertIn("ssh -o BatchMode=yes -o ConnectTimeout=8", cmd)
        self.assertIn("--include=/projects/***", cmd)
        self.assertIn("--include=/epic-delivery/***", cmd)
        self.assertEqual(cmd[-3:], ["--exclude=*", "claude-host-1:.claude/", f"{self.dest}/"])
        self.assertNotIn("--delete", cmd)

    def test_success_marks_online_and_creates_destination(self):
        run = FakeRun(done(0))
        s = self.sync(run)
        self.assertTrue(s.once())
        self.assertTrue(self.dest.is_dir())
        self.assertEqual(s.status(), {"state": "online", "last_ok": 1000.0, "last_try": 1000.0, "error": None})
        self.assertEqual(run.calls[0][1]["timeout"], 7)

    def test_vanished_or_partial_files_still_count_as_online(self):
        for code in (23, 24):
            s = self.sync(FakeRun(done(code, "file has vanished")))
            self.assertTrue(s.once())
            self.assertEqual(s.status()["state"], "online")

    def test_unreachable_host_goes_offline_and_keeps_last_good_copy_time(self):
        s = self.sync(FakeRun(done(0), done(255, "ssh: connect to host 1.2.3.4 port 22: Operation timed out\n"
                                                "rsync: connection unexpectedly closed (0 bytes received so far)\n")))
        s.once()
        self.now[0] = 1050.0
        self.assertFalse(s.once())
        st = s.status()
        self.assertEqual(st["state"], "offline")
        self.assertEqual(st["last_ok"], 1000.0)
        self.assertEqual(st["last_try"], 1050.0)
        self.assertEqual(st["error"], "rsync: connection unexpectedly closed (0 bytes received so far)")

    def test_failure_with_no_message_names_the_exit_code(self):
        s = self.sync(FakeRun(done(12)))
        s.once()
        self.assertEqual(s.status()["error"], "rsync exited with code 12")

    def test_timeout_goes_offline(self):
        s = self.sync(FakeRun(subprocess.TimeoutExpired(cmd="rsync", timeout=7)))
        self.assertFalse(s.once())
        self.assertEqual(s.status()["state"], "offline")
        self.assertEqual(s.status()["error"], "No answer within 7 s.")

    def test_missing_rsync_goes_offline(self):
        s = self.sync(FakeRun(FileNotFoundError("No such file or directory: 'rsync'")))
        self.assertFalse(s.once())
        self.assertIn("rsync", s.status()["error"])

    def test_recovers_after_offline(self):
        s = self.sync(FakeRun(done(255, "timed out"), done(0)))
        s.once()
        self.now[0] = 2000.0
        s.once()
        self.assertEqual(s.status(), {"state": "online", "last_ok": 2000.0, "last_try": 2000.0, "error": None})

    def test_loop_runs_until_stopped(self):
        holder = {}

        def run(cmd, **kwargs):
            holder["sync"].stop()
            return done(0)

        holder["sync"] = s = self.sync(run)
        t = threading.Thread(target=s.loop)
        t.start()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(s.status()["state"], "online")

    def test_refuses_names_that_are_not_host_aliases(self):
        for bad in ("-oProxyCommand=touch /tmp/x", "", "a b", "host;rm", "../x"):
            with self.assertRaises(ValueError):
                server.HostSync(bad, self.dest)


class SshAliasesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "claude-hosts").mkdir()
        (self.root / "claude-hosts" / "claude-host-2").write_text("Host claude-host-2\n  HostName 10.0.0.2\n")
        (self.root / "claude-hosts" / "claude-host-1").write_text("Host claude-host-1\n  HostName 10.0.0.1\n")
        (self.root / "config").write_text(
            "Include claude-hosts/*\n"
            "# Host claude-host-7\n"
            "Host claude-host-* !claude-host-9\n  User ubuntu\n"
            "Host github.com claude-host-3\n  User git\n"
            "Host=claude-host-4\n"
            "Host claude-host-1\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_includes_and_skips_patterns_and_other_hosts(self):
        found = server.ssh_aliases(self.root / "config")
        self.assertEqual(found, ["claude-host-1", "claude-host-2", "claude-host-3", "claude-host-4"])

    def test_custom_pattern(self):
        self.assertEqual(server.ssh_aliases(self.root / "config", "github.*"), ["github.com"])

    def test_missing_config_gives_no_hosts(self):
        self.assertEqual(server.ssh_aliases(self.root / "nope"), [])

    def test_parse_hosts(self):
        self.assertEqual(server.parse_hosts("none", "x"), [])
        self.assertEqual(server.parse_hosts("", "x"), [])
        self.assertEqual(server.parse_hosts("h1, h2,h1", "x"), ["h1", "h2"])
        self.assertEqual(server.parse_hosts("auto", "claude-host-[12]", self.root / "config"),
                         ["claude-host-1", "claude-host-2"])
        for bad in ("h1,-oProxyCommand=x", "laptop"):
            with self.assertRaises(SystemExit):
                server.parse_hosts(bad, "x")


class MultiHostDataTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.saved = (server.SOURCES, server.RESOLVED_FILE)
        server.RESOLVED_FILE = root / "data" / "resolved.json"
        now = time.time()
        self.laptop = server.Source("laptop", root / "laptop" / ".claude")
        self.host1 = server.Source("claude-host-1", root / "hosts" / "claude-host-1" / "claude", remote=True)
        self.host2 = server.Source("claude-host-2", root / "hosts" / "claude-host-2" / "claude",
                                   sync=StubSync("offline", "ssh: connect to host port 22: Operation timed out", 5.0))
        server.SOURCES = [self.laptop, self.host1, self.host2]

        local = self.laptop.projects / LOCAL_FOLDER
        write_session(local, "lap-1", "/Users/someone/dev/CollectiveUnconscious", "Run the orchestrator", now - 600)
        write_subagent(local, "lap-1", "agent-lap", "reviewer for AW-900", now - 500)

        remote = self.host1.projects / REMOTE_FOLDER
        write_session(remote, "h1-new", "/home/ubuntu/worktrees/cng-AW-1214-saved-trends-for-you",
                      "You are the coder for AW-1214 and AW-1213", now - 300)
        write_subagent(remote, "h1-new", "agent-h1", "click test", now - 200)
        old = write_session(remote, "h1-old", "/home/ubuntu/worktrees/cng-AW-1214-saved-trends-for-you",
                            "Old run", now - 5 * 86400)
        age(old, 5 * 86400)

        stale = self.host2.projects / "-home-ubuntu-src-CollectiveUnconscious"
        write_session(stale, "h2-old", "/home/ubuntu/src/CollectiveUnconscious", "Last week", now - 4 * 86400)
        age(stale / "h2-old.jsonl", 4 * 86400)
        write_session(stale, "h2-live", "/home/ubuntu/src/CollectiveUnconscious", "Copied before it went offline",
                      now - 120)

    def tearDown(self):
        server.SOURCES, server.RESOLVED_FILE = self.saved
        self.tmp.cleanup()

    def test_projects_list_every_host_with_unique_ids(self):
        projects = {p["id"]: p for p in server.list_projects()}
        self.assertEqual(set(projects), {LOCAL_FOLDER, f"claude-host-1:{REMOTE_FOLDER}",
                                         "claude-host-2:-home-ubuntu-src-CollectiveUnconscious"})
        remote = projects[f"claude-host-1:{REMOTE_FOLDER}"]
        self.assertEqual(remote["host"], "claude-host-1")
        self.assertEqual(remote["label"], "worktrees-cng-AW-1214-saved-trends-for-you")
        self.assertEqual(remote["sessions"], 2)
        self.assertEqual(remote["subagents"], 1)
        self.assertEqual(projects[LOCAL_FOLDER]["host"], "laptop")

    def test_find_project_keeps_hosts_apart_and_refuses_escapes(self):
        self.assertEqual(server.find_project(f"claude-host-1:{REMOTE_FOLDER}"),
                         (self.host1, self.host1.projects / REMOTE_FOLDER))
        self.assertEqual(server.find_project(LOCAL_FOLDER), (self.laptop, self.laptop.projects / LOCAL_FOLDER))
        for bad in (REMOTE_FOLDER, f"claude-host-2:{REMOTE_FOLDER}", f"laptop:{LOCAL_FOLDER}",
                    "claude-host-1:..", "claude-host-1:../../laptop", "claude-host-9:x", "claude-host-1:", "", None):
            self.assertIsNone(server.find_project(bad), bad)

    def test_single_remote_project_labels_sessions_and_subagents_with_host(self):
        d = server.project_data(f"claude-host-1:{REMOTE_FOLDER}")
        self.assertEqual({s["id"] for s in d["sessions"]}, {"h1-new", "h1-old"})
        self.assertTrue(all(s["host"] == "claude-host-1" for s in d["sessions"]))
        self.assertEqual([(a["id"], a["host"], a["parent"]) for a in d["agents"]],
                         [("agent-h1", "claude-host-1", "h1-new")])
        s = next(s for s in d["sessions"] if s["id"] == "h1-new")
        self.assertEqual(s["project"], f"claude-host-1:{REMOTE_FOLDER}")
        self.assertEqual(s["workdir"], "cng-AW-1214-saved-trends-for-you")
        self.assertEqual(s["status"], "turn_ended")

    def test_remote_session_takes_ticket_from_its_folder_and_passes_it_to_subagents(self):
        d = server.project_data(f"claude-host-1:{REMOTE_FOLDER}")
        s = next(s for s in d["sessions"] if s["id"] == "h1-new")
        self.assertEqual(s["ticket_key"], "AW-1214")
        self.assertEqual(d["agents"][0]["group"], {"key": "AW-1214", "role": None})

    def test_all_view_merges_hosts_and_drops_sessions_older_than_the_window(self):
        d = server.project_data("all")
        self.assertEqual(sorted((s["host"], s["id"]) for s in d["sessions"]),
                         [("claude-host-1", "h1-new"), ("claude-host-2", "h2-live"), ("laptop", "lap-1")])
        self.assertEqual(sorted((a["host"], a["id"]) for a in d["agents"]),
                         [("claude-host-1", "agent-h1"), ("laptop", "agent-lap")])
        lap = next(s for s in d["sessions"] if s["id"] == "lap-1")
        self.assertIsNone(lap["ticket_key"])
        self.assertEqual(next(a for a in d["agents"] if a["id"] == "agent-lap").get("group"), None)

    def test_all_view_window_can_be_widened(self):
        d = server.project_data("all", all_hours=24 * 7)
        self.assertEqual({s["id"] for s in d["sessions"]}, {"lap-1", "h1-new", "h1-old", "h2-live", "h2-old"})

    def test_data_reports_each_host_state(self):
        hosts = {h["name"]: h for h in server.project_data("all")["hosts"]}
        self.assertEqual(hosts["laptop"]["state"], "local")
        self.assertFalse(hosts["laptop"]["remote"])
        self.assertEqual(hosts["claude-host-1"]["state"], "online")
        self.assertEqual(hosts["claude-host-2"]["state"], "offline")
        self.assertEqual(hosts["claude-host-2"]["last_ok"], 5.0)
        self.assertIn("timed out", hosts["claude-host-2"]["error"])

    def test_offline_host_still_shows_its_copied_sessions(self):
        d = server.project_data("claude-host-2:-home-ubuntu-src-CollectiveUnconscious")
        self.assertEqual({s["id"] for s in d["sessions"]}, {"h2-old", "h2-live"})

    def test_host_with_no_copy_yet_is_skipped(self):
        empty = server.Source("claude-host-3", Path(self.tmp.name) / "hosts" / "claude-host-3" / "claude",
                              sync=StubSync("connecting"))
        server.SOURCES.append(empty)
        d = server.project_data("all")
        self.assertEqual(len(d["sessions"]), 3)
        self.assertEqual(d["hosts"][-1]["state"], "connecting")

    def test_unknown_project(self):
        self.assertEqual(server.project_data("claude-host-1:nope"), {"error": "unknown project"})

    def test_ticket_key(self):
        self.assertEqual(server.ticket_key("/w/cng-AW-1214-x", None), "AW-1214")
        self.assertEqual(server.ticket_key("/w/plain", "Fix AW-7 now"), "AW-7")
        self.assertIsNone(server.ticket_key("/w/cng-AW-1-and-AW-2", None))
        self.assertIsNone(server.ticket_key(None, None))


def user_line(at, content):
    return {"type": "user", "timestamp": iso(at), "cwd": "/w", "message": {"role": "user", "content": content}}


def end_turn_line(at):
    return {"type": "assistant", "timestamp": iso(at), "requestId": f"r{at}",
            "message": {"model": "claude-opus-5-5", "stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": 1, "output_tokens": 1}}}


MODEL_COMMAND = [
    "<local-command-caveat>Caveat: The messages below were generated by the user while running local commands.</local-command-caveat>",
    "<command-name>/model</command-name>\n            <command-message>model</command-message>\n            <command-args>opusplan</command-args>",
    "<local-command-stdout>Set model to `Opus in plan mode, else Sonnet`</local-command-stdout>",
]


class LocalCommandStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (server.SOURCES, server.RESOLVED_FILE)
        root = Path(self.tmp.name)
        server.RESOLVED_FILE = root / "resolved.json"
        self.source = server.Source("claude-host-1", root / "claude", remote=True)
        server.SOURCES = [self.source]
        self.pdir = self.source.projects / "-home-ubuntu-w"
        self.pdir.mkdir(parents=True)
        self.t = time.time() - 3 * 3600

    def tearDown(self):
        server.SOURCES, server.RESOLVED_FILE = self.saved
        self.tmp.cleanup()

    def status_of(self, lines):
        (self.pdir / "s1.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        d = server.project_data("claude-host-1:-home-ubuntu-w")
        return d["sessions"][0]

    def test_slash_command_after_finished_turn_stays_turn_ended(self):
        t = self.t
        s = self.status_of([user_line(t, "Read the brief"), end_turn_line(t + 60),
                            *[user_line(t + 120, x) for x in MODEL_COMMAND]])
        self.assertEqual(s["status"], "turn_ended")
        self.assertAlmostEqual(s["since"], t + 60, delta=1)

    def test_slash_command_as_text_blocks_stays_turn_ended(self):
        t = self.t
        blocks = [{"type": "text", "text": x} for x in MODEL_COMMAND]
        s = self.status_of([user_line(t, "Read the brief"), end_turn_line(t + 60), user_line(t + 120, blocks)])
        self.assertEqual(s["status"], "turn_ended")

    def test_compact_output_stays_turn_ended(self):
        t = self.t
        s = self.status_of([user_line(t, "hi"), end_turn_line(t + 5),
                            user_line(t + 10, "<local-command-stdout>Compacted </local-command-stdout>")])
        self.assertEqual(s["status"], "turn_ended")

    def test_compact_summary_and_command_stay_turn_ended(self):
        t = self.t
        summary = {**user_line(t + 70, "This session is being continued from a previous conversation."),
                   "isCompactSummary": True}
        s = self.status_of([user_line(t, "hi"), end_turn_line(t + 5), summary,
                            user_line(t + 10, "<command-name>/compact</command-name>"),
                            user_line(t + 70, "<local-command-stdout>Compacted </local-command-stdout>")])
        self.assertEqual(s["status"], "turn_ended")

    def test_real_message_with_no_reply_still_stops(self):
        t = self.t
        s = self.status_of([user_line(t, "Read the brief"), end_turn_line(t + 60), user_line(t + 120, "Now fix it")])
        self.assertEqual(s["status"], "stopped")

    def test_tool_result_with_no_reply_still_stops(self):
        t = self.t
        s = self.status_of([user_line(t, "Read the brief"), end_turn_line(t + 60),
                            user_line(t + 120, [{"type": "tool_result", "tool_use_id": "x", "content": "done"}])])
        self.assertEqual(s["status"], "stopped")

    def test_message_that_only_mentions_a_tag_counts_as_real(self):
        t = self.t
        s = self.status_of([user_line(t, "hi"), end_turn_line(t + 5),
                            user_line(t + 10, "Why did <command-name> show up?")])
        self.assertEqual(s["status"], "stopped")

    def test_prompt_skips_a_leading_slash_command(self):
        t = self.t
        s = self.status_of([*[user_line(t, x) for x in MODEL_COMMAND], user_line(t + 5, "Read ~/briefs/AW-1-coder.md"),
                            end_turn_line(t + 10)])
        self.assertEqual(s["title"], "Read ~/briefs/AW-1-coder.md")

    def test_is_local_command(self):
        self.assertTrue(server.is_local_command("  <local-command-stdout>x</local-command-stdout>"))
        self.assertTrue(server.is_local_command("<command-name>/clear</command-name>"))
        self.assertFalse(server.is_local_command("please run <command-name>"))
        self.assertFalse(server.is_local_command(None))


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.saved = (server.SOURCES, server.RESOLVED_FILE)
        server.RESOLVED_FILE = root / "data" / "resolved.json"
        self.host1 = server.Source("claude-host-1", root / "claude-host-1" / "claude", remote=True)
        server.SOURCES = [server.Source("laptop", root / "laptop"), self.host1]
        write_session(self.host1.projects / REMOTE_FOLDER, "h1", "/home/ubuntu/w", "hi", time.time() - 60)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        server.SOURCES, server.RESOLVED_FILE = self.saved
        self.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return json.loads(r.read())

    def post(self, body):
        req = urllib.request.Request(self.base + "/api/resolve", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_projects_endpoint_returns_hosts(self):
        r = self.get("/api/projects")
        self.assertEqual([h["name"] for h in r["hosts"]], ["laptop", "claude-host-1"])
        self.assertEqual(r["projects"][0]["id"], f"claude-host-1:{REMOTE_FOLDER}")
        self.assertEqual(r["all_hours"], server.ALL_HOURS)

    def test_data_endpoint_for_all(self):
        r = self.get("/api/data?project=all")
        self.assertEqual([(s["host"], s["id"]) for s in r["sessions"]], [("claude-host-1", "h1")])

    def test_resolve_accepts_remote_and_all_projects_only(self):
        self.assertEqual(self.post({"project": f"claude-host-1:{REMOTE_FOLDER}", "key": "session:h1"})[0], 200)
        self.assertEqual(self.post({"project": "all", "key": "session:h1"})[0], 200)
        saved = json.loads(server.RESOLVED_FILE.read_text())
        self.assertIn("session:h1", saved[f"claude-host-1:{REMOTE_FOLDER}"])
        self.assertIn("session:h1", saved["all"])
        for bad in ("claude-host-1:..", "claude-host-1:../x", REMOTE_FOLDER):
            self.assertEqual(self.post({"project": bad, "key": "session:h1"})[0], 400, bad)


if __name__ == "__main__":
    unittest.main()
