import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import pushary_plugin as plugin
from pushary_plugin import gate, shared_rules
from installed_plugin_hook import HERMES_REDACTIONS_THAT_HIDE_A_STEP, HOST_REDACTION_FLAG, SMOKE_SECRET

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
HOOK_RUNNER = Path(__file__).resolve().parent / "installed_plugin_hook.py"
MCP_PATH = "/api/mcp/mcp"
GATE_PATH = "/api/agent/gate"
SMOKE_API_KEY = "pk_smoke.sk_smoke"
SMOKE_SESSION = "smoke-session"
GATED_TOOL = "terminal"
GATED_COMMAND = "git push --force origin main"
HOOK_TIMEOUT_SECONDS = 90
LOOPBACK = "127.0.0.1"
CHILD_ENVIRONMENT_PREFIXES = ("PUSHARY_", "HERMES_")
APPROVAL_ANSWER = "yes"
DENIAL_ANSWER = "no"
READ_ONLY_COMMAND = "cd src && ls -la"
REMOTE_COMMAND = "ssh deploy@10.0.0.5 'systemctl restart api'"
RULE_REASON = "Your Pushary rule blocks ssh from Hermes."
STOPPED_REASON = "Everything is stopped in Pushary."
GATE_ALLOWS = json.dumps({"kind": "allow", "source": "allowlist", "policy": {}}).encode("utf-8")
GATE_ASKS = json.dumps({"kind": "ask", "deadlineSeconds": 50, "policy": {}}).encode("utf-8")
GATE_DENIES = json.dumps({"kind": "deny", "reason": RULE_REASON, "policy": {}}).encode("utf-8")
GATE_STOPPED = json.dumps({"kind": "kill", "reason": STOPPED_REASON}).encode("utf-8")
SLOWER_THAN_THE_CONSULT_SECONDS = shared_rules.CONSULT_TIMEOUT_SECONDS + 1.5


class GateReply:
    def __init__(self, body=GATE_ASKS, status=200, delay_seconds=0.0, location=None):
        self.body = body
        self.status = status
        self.delay_seconds = delay_seconds
        self.location = location


class StubPushary:
    def __init__(self):
        self.answer = APPROVAL_ANSWER
        self.gate_reply = GateReply()
        self.calls = []
        self.gate_requests = []
        self.other_paths = []
        self.authorizations = set()
        self._lock = threading.Lock()
        self._server = http.server.ThreadingHTTPServer((LOOPBACK, 0), self._handler_class())
        self.url = f"http://{LOOPBACK}:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, name="stub-pushary", daemon=True).start()

    def reset(self, answer, gate_reply=None):
        with self._lock:
            self.answer = answer
            self.gate_reply = gate_reply or GateReply()
            self.calls.clear()
            self.gate_requests.clear()
            self.other_paths.clear()
            self.authorizations.clear()

    def tool_names(self):
        return [name for name, _ in self.calls]

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def _reply_to_tool(self, name, arguments):
        with self._lock:
            self.calls.append((name, arguments))
            if name == "ask_user":
                return {"correlationId": f"smoke-{len(self.calls)}", "answered": False,
                        "status": "pending", "nextAction": "wait_for_answer"}
            if name == "wait_for_answer":
                return {"answered": True, "value": self.answer}
            return {"cancelled": True, "cancelledByThisCall": True}

    def _judge(self, request, authorization):
        with self._lock:
            self.gate_requests.append(json.loads(request))
            self.authorizations.add(authorization)
            return self.gate_reply

    def _handler_class(self):
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, status, encoded, location=None):
                try:
                    self.send_response(status)
                    if location is not None:
                        self.send_header("Location", location)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == GATE_PATH:
                    reply = stub._judge(body, self.headers.get("Authorization"))
                    time.sleep(reply.delay_seconds)
                    self._send(reply.status, reply.body, reply.location)
                    return
                if self.path != MCP_PATH:
                    stub.other_paths.append(self.path)
                    self.send_error(404)
                    return
                stub.authorizations.add(self.headers.get("Authorization"))
                call = json.loads(body)["params"]
                reply = stub._reply_to_tool(call["name"], call["arguments"])
                encoded = json.dumps({"jsonrpc": "2.0", "id": 1,
                                      "result": {"content": [{"type": "text", "text": json.dumps(reply)}]}}).encode("utf-8")
                self._send(200, encoded)

            def do_GET(self):
                stub.other_paths.append(self.path)
                self.send_error(404)

            def log_message(self, *args):
                return None

        return Handler


def install_by_hand(hermes_home: Path) -> Path:
    plugins = hermes_home / "plugins"
    plugins.mkdir(parents=True)
    installed = plugins / "pushary"
    shutil.copytree(PACKAGE_ROOT / "pushary_plugin", installed, ignore=shutil.ignore_patterns("__pycache__"))
    return installed


def unreachable_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((LOOPBACK, 0))
        port = probe.getsockname()[1]
    return f"http://{LOOPBACK}:{port}"


def child_environment(home: Path, base_url: str) -> dict:
    inherited = {key: value for key, value in os.environ.items() if not key.upper().startswith(CHILD_ENVIRONMENT_PREFIXES)}
    return {
        **inherited,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "HERMES_HOME": str(home / ".hermes"),
        "PUSHARY_BASE_URL": base_url,
        "PUSHARY_API_KEY": SMOKE_API_KEY,
        "PUSHARY_GATE_TOOLS": GATED_TOOL,
        "PUSHARY_GATE_TIMEOUT_MS": "15000",
    }


class InstalledPluginCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sandbox = tempfile.TemporaryDirectory(prefix="pushary-hermes-installed-", ignore_cleanup_errors=True)
        cls.home = Path(cls.sandbox.name)
        cls.installed = install_by_hand(cls.home / ".hermes")
        cls.pushary = StubPushary()

    @classmethod
    def tearDownClass(cls):
        cls.pushary.close()
        cls.sandbox.cleanup()

    def _run_hook(self, base_url, turn_id, command=GATED_COMMAND, *flags):
        completed = subprocess.run(
            [sys.executable, "-I", str(HOOK_RUNNER), str(self.installed), GATED_TOOL, command, SMOKE_SESSION, turn_id, *flags],
            env=child_environment(self.home, base_url), cwd=str(self.home),
            capture_output=True, text=True, timeout=HOOK_TIMEOUT_SECONDS,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(Path(result["pluginFile"]).resolve(), (self.installed / "__init__.py").resolve())
        return result["directive"]


class InstalledPluginGateTest(InstalledPluginCase):
    def _assert_one_question_was_asked_and_read(self):
        self.assertEqual(self.pushary.tool_names(), ["ask_user", "wait_for_answer"])
        (_, asked), (_, waited) = self.pushary.calls
        self.assertEqual(asked["type"], "confirm")
        self.assertEqual(asked["toolName"], GATED_TOOL)
        self.assertEqual(asked["sessionId"], SMOKE_SESSION)
        self.assertIs(asked["wait"], False)
        self.assertEqual(waited["correlationId"], "smoke-1")
        self.assertEqual(self.pushary.authorizations, {f"Bearer {SMOKE_API_KEY}"})
        self.assertEqual(self.pushary.other_paths, [])

    def test_an_approval_on_the_phone_lets_the_command_run(self):
        self.pushary.reset(APPROVAL_ANSWER)
        directive = self._run_hook(self.pushary.url, "turn-approve")
        self.assertIsNone(directive)
        self._assert_one_question_was_asked_and_read()

    def test_a_denial_on_the_phone_blocks_the_command(self):
        self.pushary.reset(DENIAL_ANSWER)
        directive = self._run_hook(self.pushary.url, "turn-deny")
        self.assertEqual(directive, {"action": "block", "message": gate.USER_DENIED_REASON})
        self._assert_one_question_was_asked_and_read()

    def test_an_unreachable_pushary_blocks_the_command(self):
        self.pushary.reset(APPROVAL_ANSWER)
        directive = self._run_hook(unreachable_url(), "turn-unreachable")
        self.assertEqual(directive, plugin._block_unapproved(GATED_TOOL))
        self.assertEqual(self.pushary.calls, [])

    def test_without_host_redaction_the_rules_are_never_sent_the_command(self):
        self.pushary.reset(APPROVAL_ANSWER, GateReply(GATE_ALLOWS))
        self.assertIsNone(self._run_hook(self.pushary.url, "turn-no-redaction", READ_ONLY_COMMAND))
        self.assertEqual(self.pushary.gate_requests, [])
        self._assert_one_question_was_asked_and_read()


class InstalledPluginSharedRulesTest(InstalledPluginCase):
    def _consult(self, gate_reply, turn_id, command=REMOTE_COMMAND, answer=APPROVAL_ANSWER):
        self.pushary.reset(answer, gate_reply)
        return self._run_hook(self.pushary.url, turn_id, command, HOST_REDACTION_FLAG)

    def _assert_the_rules_were_asked_once(self, command):
        self.assertEqual(len(self.pushary.gate_requests), 1)
        asked = self.pushary.gate_requests[0]
        self.assertEqual({key: asked[key] for key in ("v", "source", "toolName", "toolInputs", "sessionId")}, {
            "v": 1, "source": "hermes", "toolName": GATED_TOOL, "toolInputs": [{"command": command}], "sessionId": SMOKE_SESSION,
        })
        self.assertEqual(self.pushary.authorizations, {f"Bearer {SMOKE_API_KEY}"})

    def _assert_the_rules_were_asked_then_the_person(self):
        self.assertEqual(len(self.pushary.gate_requests), 1)
        self.assertEqual(self.pushary.tool_names(), ["ask_user", "wait_for_answer"])

    def test_a_command_the_rules_allow_runs_without_a_question(self):
        directive = self._consult(GateReply(GATE_ALLOWS), "turn-rule-allows", READ_ONLY_COMMAND)
        self.assertIsNone(directive)
        self._assert_the_rules_were_asked_once(READ_ONLY_COMMAND)
        self.assertEqual(self.pushary.calls, [])

    def test_a_command_the_rules_deny_is_blocked_with_their_reason_and_nobody_is_asked(self):
        directive = self._consult(GateReply(GATE_DENIES), "turn-rule-denies")
        self.assertEqual(directive, {"action": "block", "message": RULE_REASON})
        self._assert_the_rules_were_asked_once(REMOTE_COMMAND)
        self.assertEqual(self.pushary.calls, [])

    def test_the_kill_switch_blocks_the_command_and_nobody_is_asked(self):
        directive = self._consult(GateReply(GATE_STOPPED), "turn-stopped", READ_ONLY_COMMAND)
        self.assertEqual(directive, {"action": "block", "message": STOPPED_REASON})
        self.assertEqual(self.pushary.calls, [])

    def test_a_command_the_rules_ask_about_goes_to_the_phone(self):
        self.assertIsNone(self._consult(GateReply(GATE_ASKS), "turn-rule-asks"))
        self._assert_the_rules_were_asked_then_the_person()
        denied = self._consult(GateReply(GATE_ASKS), "turn-rule-asks-denied", answer=DENIAL_ANSWER)
        self.assertEqual(denied, {"action": "block", "message": gate.USER_DENIED_REASON})

    def test_a_failing_or_unreadable_gate_still_asks_and_never_approves_alone(self):
        for name, reply in (
            ("server-error", GateReply(json.dumps({"kind": "allow"}).encode("utf-8"), status=500)),
            ("not-found", GateReply(b"{}", status=404)),
            ("garbage", GateReply(b"<html>upstream timeout</html>")),
            ("unknown-kind", GateReply(json.dumps({"kind": "approve"}).encode("utf-8"))),
            ("not-an-object", GateReply(json.dumps(["allow"]).encode("utf-8"))),
        ):
            with self.subTest(name):
                self.assertEqual(self._consult(reply, f"turn-{name}", READ_ONLY_COMMAND, answer=DENIAL_ANSWER),
                                 {"action": "block", "message": gate.USER_DENIED_REASON})
                self._assert_the_rules_were_asked_then_the_person()

    def test_a_gate_slower_than_its_timeout_still_asks(self):
        reply = GateReply(GATE_ALLOWS, delay_seconds=SLOWER_THAN_THE_CONSULT_SECONDS)
        started = time.monotonic()
        directive = self._consult(reply, "turn-slow-gate", READ_ONLY_COMMAND, answer=DENIAL_ANSWER)
        self.assertEqual(directive, {"action": "block", "message": gate.USER_DENIED_REASON})
        self._assert_the_rules_were_asked_then_the_person()
        self.assertLess(time.monotonic() - started, SLOWER_THAN_THE_CONSULT_SECONDS)

    def test_a_command_redaction_would_change_is_asked_without_consulting_the_rules(self):
        commands = [f"curl -H 'Authorization: {SMOKE_SECRET}' https://api.example.com", *HERMES_REDACTIONS_THAT_HIDE_A_STEP]
        for index, command in enumerate(commands):
            with self.subTest(command):
                directive = self._consult(GateReply(GATE_ALLOWS), f"turn-redacted-{index}", command, answer=DENIAL_ANSWER)
                self.assertEqual(directive, {"action": "block", "message": gate.USER_DENIED_REASON})
                self.assertEqual(self.pushary.gate_requests, [])
                self.assertEqual(self.pushary.tool_names(), ["ask_user", "wait_for_answer"])

    def test_a_redirecting_gate_is_not_followed_and_the_person_is_asked(self):
        reply = GateReply(GATE_ALLOWS, status=302, location=GATE_PATH)
        directive = self._consult(reply, "turn-redirect", READ_ONLY_COMMAND, answer=DENIAL_ANSWER)
        self.assertEqual(directive, {"action": "block", "message": gate.USER_DENIED_REASON})
        self._assert_the_rules_were_asked_then_the_person()
        self.assertEqual(self.pushary.other_paths, [])

    def test_an_unreachable_pushary_blocks_the_command(self):
        self.pushary.reset(APPROVAL_ANSWER, GateReply(GATE_ALLOWS))
        directive = self._run_hook(unreachable_url(), "turn-unreachable-rules", READ_ONLY_COMMAND, HOST_REDACTION_FLAG)
        self.assertEqual(directive, plugin._block_unapproved(GATED_TOOL))
        self.assertEqual(self.pushary.calls, [])
        self.assertEqual(self.pushary.gate_requests, [])


if __name__ == "__main__":
    unittest.main()
