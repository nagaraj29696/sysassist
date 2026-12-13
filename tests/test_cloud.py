"""Claude and Gemini against a stand-in server: request shape, tools, secrets."""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from sysassist import agent, cloud, keys, settings, store


def claude_events(*blocks):
    events = [{"type": "message_start", "message": {"usage": {"input_tokens": 10}}}]
    for i, (start, deltas) in enumerate(blocks):
        events.append({"type": "content_block_start", "index": i, "content_block": start})
        events += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        events.append({"type": "content_block_stop", "index": i})
    return events + [{"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                      "usage": {"output_tokens": 5}}]


class Fake(BaseHTTPRequestHandler):
    turns, seen = [], []

    def do_GET(self):
        data = ({"data": [{"id": "claude-x"}, {"id": "claude-old", "lifecycle": "retired"}]}
                if "/v1/models" in self.path else
                {"models": [{"name": "models/gemini-x", "supportedGenerationMethods": ["generateContent"]},
                            {"name": "models/gemini-x-tts", "supportedGenerationMethods": ["generateContent"]},
                            {"name": "models/gemini-embedding", "supportedGenerationMethods": ["embedContent"]}]})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.path, dict(self.headers), body))
        status, events = self.turns.pop(0)
        self.send_response(status)
        self.end_headers()
        if status != 200:
            self.wfile.write(json.dumps(events).encode())
            return
        for e in events:
            self.wfile.write(f"data: {json.dumps(e)}\n\n".encode())

    def log_message(self, *a):
        pass


class Events(agent.Events):
    text = ""

    def token(self, t):
        self.text += t


class CloudModels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        url = f"http://127.0.0.1:{self.server.server_port}"
        for target, name, value in ((store, "DIR", tmp.name), (settings, "DIR", tmp.name),
                                    (keys, "FILE", f"{tmp.name}/keys.json"), (keys, "USE_KEYRING", False),
                                    (cloud, "CLAUDE_URL", url), (cloud, "GEMINI_URL", url)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        Fake.turns, Fake.seen = [], []
        keys.put("claude", "test-claude-key")
        keys.put("gemini", "test-gemini-key")

    def ask(self, model, question):
        events = Events()
        a = agent.Agent(model, dict(settings.DEFAULTS))
        a.ask(question, events)
        return a, events

    def test_key_file_is_private_and_removable(self):
        self.assertEqual(os.stat(keys.FILE).st_mode & 0o777, 0o600)
        keys.put("claude", "")
        self.assertEqual(keys.get("claude"), "")

    def test_model_lists(self):
        self.assertEqual([m["name"] for m in cloud.list_models("claude")], ["claude::claude-x"])
        self.assertEqual([m["name"] for m in cloud.list_models("gemini")], ["gemini::gemini-x"])

    def test_claude_tool_round_trip(self):
        Fake.turns = [
            (200, claude_events(
                ({"type": "thinking", "thinking": ""}, [{"type": "signature_delta", "signature": "SIG"}]),
                ({"type": "tool_use", "id": "toolu_1", "name": "run_command", "input": {}},
                 [{"type": "input_json_delta", "partial_json": '{"command": '},
                  {"type": "input_json_delta", "partial_json": '"uname -s"}'}]))),
            (200, claude_events(({"type": "text", "text": ""}, [{"type": "text_delta", "text": "Linux."}])))]
        a, events = self.ask("claude::claude-x", "which os? password=hunter2")
        self.assertEqual(events.text, "Linux.")
        path, headers, first = Fake.seen[0]
        self.assertEqual(path, "/v1/messages")
        self.assertEqual({k.lower(): v for k, v in headers.items()}["x-api-key"], "test-claude-key")
        self.assertNotIn("hunter2", json.dumps(first))
        second = Fake.seen[1][2]["messages"]
        self.assertEqual(second[-2]["content"][0]["signature"], "SIG")
        result = second[-1]["content"][0]
        self.assertEqual((result["type"], result["tool_use_id"]), ("tool_result", "toolu_1"))
        self.assertIn("Linux", result["content"])
        self.assertNotIn("test-claude-key", json.dumps(store.logs()))

    def test_gemini_tool_round_trip_keeps_signature(self):
        def reply(*parts):
            return (200, [{"candidates": [{"content": {"parts": list(parts)}, "finishReason": "STOP"}]}])
        Fake.turns = [reply({"functionCall": {"name": "run_command", "args": {"command": "uname -s"},
                                              "id": "f1"}, "thoughtSignature": "GSIG"}),
                      reply({"text": "Linux."})]
        a, events = self.ask("gemini::gemini-x", "which os?")
        self.assertEqual(events.text, "Linux.")
        self.assertEqual(Fake.seen[0][0], "/models/gemini-x:streamGenerateContent?alt=sse")
        contents = Fake.seen[1][2]["contents"]
        self.assertEqual(contents[-2]["parts"][0]["thoughtSignature"], "GSIG")
        self.assertEqual(contents[-1]["parts"][0]["functionResponse"]["id"], "f1")
        overview = Fake.seen[0][2]["tools"][0]["functionDeclarations"][0]
        self.assertNotIn("parameters", overview)

    def test_switching_provider_retells_history_as_text(self):
        history = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
                   {"role": "assistant", "content": "", "tool_calls": [
                       {"function": {"name": "disk", "arguments": {}}}]},
                   {"role": "tool", "tool_name": "disk", "content": "50% used"}]
        merged = cloud._merge(cloud._turns(history, "claude-x"), cloud._claude_part)
        self.assertEqual([r for r, _ in merged], ["user", "assistant", "user"])
        self.assertNotIn("tool_result", json.dumps(merged))

    def test_bad_key_is_explained(self):
        Fake.turns = [(401, {"error": {"message": "invalid x-api-key"}})]
        with self.assertRaisesRegex(RuntimeError, "Check the API key"):
            self.ask("claude::claude-x", "hi")

    def test_redaction(self):
        for text in ("API_KEY=abc123", "Authorization: Bearer abc.def", "postgres://u:pw@db/x",
                     "sk-ant-abcdefghijklmnop", '"token": "zzz"'):
            self.assertIn("[hidden]", cloud.redact(text), text)
        self.assertEqual(cloud.redact("disk 40% used on /dev/sda1"), "disk 40% used on /dev/sda1")


if __name__ == "__main__":
    unittest.main()
