"""Run: /usr/bin/python3 -m unittest discover -s tests"""
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil

from sysassist import actions, agent, maintenance, monitor, readonly, runner, settings, store, storage


class SafetyGate(unittest.TestCase):
    def test_protected_and_self(self):
        for pid in (1, os.getpid(), os.getppid()):
            with self.assertRaises(actions.Refused):
                actions.process_action(pid)

    def test_service_rules(self):
        for verb, name in (("stop", "ssh"), ("disable", "gdm3"), ("restart", "dbus"),
                           ("stop", "--all"), ("stop", "a b"), ("stop", "*"), ("mask", "cron")):
            with self.assertRaises(actions.Refused, msg=f"{verb} {name}"):
                actions.service_action(verb, name)
        self.assertEqual(actions.service_action("restart", "cron").target, "cron.service")
        self.assertEqual(actions.service_action("disable", "cron").confirm_word, "cron")

    def test_command_rules(self):
        for cmd in ("ls\nrm x", "echo ‮", ""):
            with self.assertRaises(actions.Refused, msg=repr(cmd)):
                actions.command_action(cmd)
        self.assertEqual(actions.command_action("uptime").risk, "read")
        self.assertEqual(actions.command_action("rm -rf x").risk, "destructive")

    def test_stop_real_process(self):
        child = subprocess.Popen(["sleep", "60"])
        # our own child is not an ancestor, so it may be stopped
        ok, msg = actions.execute(actions.process_action(child.pid))
        self.assertTrue(ok, msg)
        child.wait(timeout=5)

    def test_pid_reuse_guard(self):
        child = subprocess.Popen(["sleep", "60"])
        a = actions.process_action(child.pid)
        a.started -= 1
        self.assertFalse(actions.execute(a)[0])
        self.assertTrue(psutil.pid_exists(child.pid))
        child.kill()
        child.wait()


def call(name, **args):
    return {"tool_calls": [{"function": {"name": name, "arguments": args}}]}


class FakeOllama(BaseHTTPRequestHandler):
    turns = []
    seen = []
    stall = 0

    loaded = []
    calls = []

    def do_GET(self):
        if self.path == "/api/ps":
            return self._json({"models": [{"name": n, "size": 1} for n in self.loaded]})
        self._json({"models": [{"name": "llama3.2:latest", "size": 2_000_000_000},
                               {"name": "qwen2.5:7b", "size": 4_700_000_000},
                               {"name": "nomic-embed-text", "size": 270_000_000}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/show":
            embed = "embed" in body["model"]
            return self._json({"capabilities": ["embedding"] if embed else ["completion", "tools"]})
        if self.path == "/api/generate":
            self.calls.append((body["model"], body["keep_alive"]))
            if body["keep_alive"] == 0:
                self.loaded.remove(body["model"])
            else:
                self.loaded.append(body["model"])
            return self._json({"done": True})
        self.seen.append(body)
        time.sleep(self.stall)
        try:
            self.send_response(200)
            self.end_headers()
            for msg in self.turns.pop(0):
                self.wfile.write((json.dumps({"message": msg}) + "\n").encode())
        except (OSError, IndexError):
            pass

    def _json(self, data):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, *a):
        pass


class Recorder(agent.Events):
    def __init__(self, approve=False):
        self.text, self.actions, self.yes = "", [], approve

    def token(self, t):
        self.text += t

    def approve(self, action, cancel):
        self.actions.append(action)
        if not self.yes:
            return "The user rejected this."
        return actions.execute(action, cancel)[1]


class AgentLoop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        agent.URL = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(store, "DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        FakeOllama.loaded = []
        FakeOllama.calls = []
        FakeOllama.seen, FakeOllama.turns, FakeOllama.stall = [], [], 0

    def test_command_output_reaches_model(self):
        FakeOllama.turns = [[call("run_command", command="echo marker-42")], [{"content": "Saw it."}]]
        events = Recorder(approve=True)
        agent.Agent().ask("run it", events)
        self.assertIn("marker-42", FakeOllama.seen[1]["messages"][-1]["content"])
        self.assertEqual(events.text, "Saw it.")

    def test_rejected_command_does_not_run(self):
        path = "/tmp/sysassist-should-not-exist"
        FakeOllama.turns = [[call("run_command", command=f"touch {path}")], [{"content": "ok"}]]
        agent.Agent().ask("x", Recorder(approve=False))
        self.assertFalse(os.path.exists(path))

    def test_tool_call_written_as_text(self):
        FakeOllama.turns = [[{"content": '{"name": "run_command", "parameters": '}, {"content": '{"command": "reboot"}}'}],
                            [{"content": "done"}]]
        events = Recorder()
        agent.Agent().ask("x", events)
        self.assertEqual(events.actions[0].target, "reboot")
        self.assertEqual(events.text, "done")

    def test_stop_while_model_is_busy(self):
        FakeOllama.stall = 5
        a, cancel = agent.Agent(), runner.Cancel()
        threading.Timer(0.3, cancel.set).start()
        start = time.time()
        with self.assertRaises(runner.Cancelled):
            a.ask("hello", Recorder(), cancel)
        self.assertLess(time.time() - start, 2)
        self.assertEqual(a.messages[-1]["role"], "assistant")

    def test_stop_running_command(self):
        cancel = runner.Cancel()
        threading.Timer(0.3, cancel.set).start()
        start = time.time()
        ok, message = actions.execute(actions.command_action("sleep 30 & sleep 30"), cancel)
        self.assertFalse(ok)
        self.assertLess(time.time() - start, 3)

    def test_read_only_runs_without_approval(self):
        FakeOllama.turns = [[call("run_command", command="uname -s")], [{"content": "ok"}]]
        events = Recorder()
        agent.Agent().ask("x", events)
        self.assertEqual(events.actions, [])
        self.assertIn("Linux", FakeOllama.seen[1]["messages"][-1]["content"])
        step = store.logs()[-1]["steps"][0]
        self.assertEqual(step["approval"], "not needed (read-only)")
        self.assertIn("Linux", step["output"])

    def test_auto_read_can_be_turned_off(self):
        FakeOllama.turns = [[call("run_command", command="uname -s")], [{"content": "ok"}]]
        events = Recorder()
        agent.Agent(options={**settings.DEFAULTS, "auto_read": False}).ask("x", events)
        self.assertEqual(len(events.actions), 1)

    def test_switch_frees_old_model(self):
        FakeOllama.loaded = ["old"]
        agent.switch_model("old", "new", 8192)
        self.assertEqual(FakeOllama.loaded, ["new"])
        self.assertEqual(FakeOllama.calls, [("old", 0), ("new", "30m")])

    def test_memory_on_off_and_saved(self):
        for remember, expected in ((True, 4), (False, 0)):
            FakeOllama.turns = [[{"content": "a"}], [{"content": "b"}]]
            a = agent.Agent(options={**settings.DEFAULTS, "remember": remember, "persist": True})
            a.ask("one", Recorder())
            a.ask("two", Recorder())
            self.assertEqual(len(a.memory()), expected)
            self.assertEqual(len(store.load_chat()), expected)
            a.clear_memory()
            self.assertEqual(store.load_chat(), [])

    def test_empty_reply_is_retried_without_native_tools(self):
        FakeOllama.turns = [[{"content": ""}],
                            [{"content": '<tool_call>\n{"name": "run_command", "arguments": '},
                             {"content": '{"command": "uname -s"}}\n</tool_call>'}],
                            [{"content": "It is Linux."}]]
        events = Recorder()
        agent.Agent().ask("which os", events)
        self.assertEqual(events.text, "It is Linux.")
        self.assertNotIn("tools", FakeOllama.seen[1])
        self.assertIn("Linux", FakeOllama.seen[2]["messages"][-1]["content"])

    def test_empty_twice_says_so(self):
        FakeOllama.turns = [[{"content": ""}], [{"content": "<think>hmm</think>"}]]
        events = Recorder()
        agent.Agent().ask("hi", events)
        self.assertIn("returned no answer", events.text)
        self.assertEqual(store.logs()[-1]["status"], "empty reply")

    def test_plain_text_streams_and_think_tags_are_hidden(self):
        FakeOllama.turns = [[{"content": "<think>secret"}, {"content": "</think>Hello"}, {"content": " there"}]]
        events = Recorder()
        agent.Agent().ask("hi", events)
        self.assertEqual(events.text, "Hello there")

    def test_models_skip_embeddings(self):
        self.assertEqual([m["name"] for m in agent.list_models()], ["llama3.2:latest", "qwen2.5:7b"])

    def test_storage_question_gathers_data(self):
        self.assertTrue(agent.STORAGE_WORDS.search("What is taking up my storage?"))
        self.assertTrue(agent.STORAGE_WORDS.search("show the largest files"))
        self.assertFalse(agent.STORAGE_WORDS.search("what is using my memory?"))


class ReadOnly(unittest.TestCase):
    def test_allowed(self):
        for cmd in ("free -h", "df -h", "ps aux --sort=-%mem | head -n 6", "systemctl status cron",
                    "journalctl -u cron -n 20 --no-pager", "cat /proc/meminfo", "du -sh ~/Downloads",
                    "find ~ -name '*.log' -size +10M", "ss -tulpn", "ip -br a", "docker ps -a",
                    "ollama ps", "grep -i model /proc/cpuinfo", "uname -a | grep Linux"):
            self.assertIsNotNone(readonly.parse(cmd), cmd)

    def test_needs_approval(self):
        for cmd in (
            "rm x", "echo hi", "ls; rm x", "ls && rm x", "ls > f", "cat <(rm x)", "ls $(rm x)",
            "ls `rm x`", "ls | sh", "ls | xargs rm", "find . -delete", "find . -exec rm {} ;",
            "find . -fprint out", "sort -o out", "sort --output=out", "uniq in out", "date -s now",
            "hostname evil", "systemctl stop cron", "systemctl -H host status", "journalctl --rotate",
            "journalctl -n --rotate", "journalctl -b --vacuum-size=1M", "ss -K", "ip link set x down",
            "ip -b file", "docker rm x", "docker logs -f x", "docker inspect x", "apt remove x",
            "dpkg -l --purge x", "snap remove x", "ollama rm x", "cat ~/.ssh/id_rsa",
            "cat /etc/shadow", "cat ~/notes.txt", "cat /proc/self/environ", "grep -r password /etc",
            "tail -f /var/log/syslog", "ps eww", "du --files0-from=/etc/shadow",
            "wc --files0-from=x", "ls /var/log/*", "env", "awk 1", "sed -i s/a/b/ f", "tee f",
        ):
            self.assertIsNone(readonly.parse(cmd), cmd)

    def test_pipeline_runs_without_shell(self):
        code, out = readonly.run_pipeline([["echo", "a;b"], ["wc", "-l"]])
        self.assertEqual((code, out), (0, "1"))


class VersionAndDocker(unittest.TestCase):
    def test_read_only(self):
        for cmd in ("python3 --version", "git --version", "bash --version", "python3 -V",
                    "docker --version", "docker version", "docker ps -a", "docker image ls",
                    "docker container ls -a", "docker volume ls", "docker network ls",
                    "docker compose ps", "docker compose version", "docker ps 2>/dev/null",
                    "docker ps --format '{{.Names}}'", "pip3 list", "snap version"):
            self.assertIsNotNone(readonly.parse(cmd), cmd)

    def test_still_needs_approval(self):
        for cmd in ("docker rm x", "docker stop x", "docker system prune", "docker compose up",
                    "docker volume rm x", "docker exec x ls", "docker run x --version",
                    "reboot --version", "./tool --version", "/tmp/x --version", "nosuchapp --version",
                    "python3 -c 1 --version", "make version", "rm -v", "bash -v", "pip3 install x",
                    "npm version patch", "ls > x 2>&1"):
            self.assertIsNone(readonly.parse(cmd), cmd)

    def test_docker_actions(self):
        for verb, name in (("remove", "-f"), ("stop", "a b"), ("exec", "x"), ("stop", "")):
            with self.assertRaises(actions.Refused):
                actions.docker_action(verb, name)
        self.assertEqual(actions.docker_action("stop", "web").risk, "change")
        self.assertEqual(actions.docker_action("remove", "web").confirm_word, "web")
        self.assertEqual(actions.docker_action("prune").confirm_word, "prune")


class Root(unittest.TestCase):
    def test_sudo_uses_password_dialog(self):
        a = actions.command_action("sudo useradd bob && sudo ls ~/x")
        self.assertEqual((a.risk, a.confirm_word), ("root", "run"))
        argv = actions.as_root(a.target)
        self.assertEqual(argv[:3], ["pkexec", "bash", "-c"])
        self.assertNotIn("sudo", argv[3])
        self.assertIn(os.path.expanduser("~") + "/x", argv[3])

    def test_interactive_goes_to_terminal(self):
        for cmd in ("sudo adduser bob", "passwd", "sudo apt install vlc", "sudo -u postgres psql",
                    "sudo nano /etc/hosts", "su - bob"):
            self.assertEqual(actions.command_action(cmd).risk, "terminal", cmd)
        self.assertEqual(actions.command_action("sudo apt-get install -y vlc").risk, "root")

    def test_compose(self):
        self.assertEqual(actions.docker_action("compose-down", "shop").confirm_word, "shop")
        with self.assertRaises(actions.Refused):
            actions.docker_action("compose-stop", "--all")


class Extras(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        for target, name, value in ((store, "DIR", tmp.name),
                                    (maintenance, "USER_AUTOSTART", f"{tmp.name}/user"),
                                    (maintenance, "SYSTEM_AUTOSTART", f"{tmp.name}/sys")):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_record_and_summarise(self):
        self.assertIn("No history", monitor.summary(1))
        db = monitor.database(create=True)
        with mock.patch.object(monitor, "notify"):
            recorder = monitor.Recorder()
            recorder.record(db)
            recorder.record(db)
        db.close()
        self.assertIn("2 samples", monitor.summary("1"))

    def test_alerts_only_once(self):
        alerts = monitor.Alerts()
        self.assertEqual(len(alerts.check(10, 95, ["a.service"])), 2)
        self.assertEqual(alerts.check(10, 95, ["a.service"]), [])
        alerts.check(10, 10, [])
        self.assertEqual(len(alerts.check(10, 95, [])), 1)

    def test_autostart_off_and_on(self):
        os.mkdir(f"{self.dir}/sys")
        with open(f"{self.dir}/sys/a.desktop", "w") as f:
            f.write("[Desktop Entry]\nName=A\nExec=a\n")
        for wanted in (False, True):
            maintenance.set_autostart("a.desktop", wanted)
            self.assertEqual(maintenance.autostart()[0]["enabled"], wanted)
        with self.assertRaises(ValueError):
            maintenance.set_autostart("../evil.desktop", False)


class Storage(unittest.TestCase):
    def test_names_folders_and_files(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(f"{d}/videos")
            with open(f"{d}/videos/big.bin", "wb") as f:
                f.truncate(60 * 1024**2)
            text = storage.report(path=d)
            self.assertIn("big.bin", text)
            self.assertIn("videos", text)


class DockerGroup(unittest.TestCase):
    def test_stale_session_uses_sg(self):
        with mock.patch.object(runner, "docker_group_state", return_value="stale"), \
                mock.patch.object(runner.shutil, "which", return_value="/usr/bin/sg"):
            self.assertEqual(runner.with_docker_group(["docker", "ps", "--format", "{{json .}}"]),
                             ["sg", "docker", "-c", "docker ps --format '{{json .}}'"])
            self.assertEqual(runner.with_docker_group(["ls"]), ["ls"])
        with mock.patch.object(runner, "docker_group_state", return_value="ok"):
            self.assertEqual(runner.with_docker_group(["docker", "ps"]), ["docker", "ps"])


if __name__ == "__main__":
    unittest.main()
