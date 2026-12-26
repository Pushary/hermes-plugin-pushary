import contextvars
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import pushary_plugin as plugin
from pushary_plugin import agent_bus, api, tools

FAKE_HELPER = Path(__file__).with_name("fake_bus_helper.py")
WAIT_SECONDS = 10


def wait_until(condition):
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("the expected state never came")


def queued_message(message_id, state="queued", expires_in_seconds=600):
    return {
        "state": state,
        "route": "next_agent_action",
        "sender": {"vendor": "Codex", "label": "codex", "project": "app"},
        "message": {"id": message_id, "text": "SECRET TEXT", "expiresAtMs": int((time.time() + expires_in_seconds) * 1000)},
    }


@unittest.skipIf(os.name == "nt", "the fake helper is a POSIX script")
class AgentBusTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.root = self.home / ".pushary"
        (self.root / "bin").mkdir(parents=True)
        (self.root / "bus").mkdir()
        self.project = self.home / "project"
        self.project.mkdir()
        self.helper = self.root / "bin" / "pushary-mcp"
        self.helper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_HELPER}"\n', encoding="utf-8")
        self.helper.chmod(0o755)
        self.configure_helper()
        environment = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "UNRELATED_SECRET": "do-not-share"}
        for patcher in (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(api, "_configured_key", return_value="pk_test.key"),
            mock.patch.object(agent_bus, "_session_folder", return_value=str(self.project)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(lambda: wait_until(lambda: not self.threads_named(agent_bus.LEAVE_THREAD_NAME)))
        self.addCleanup(agent_bus.leave_all)

    def configure_helper(self, **settings):
        (self.root / "fake-helper.json").write_text(json.dumps(settings), encoding="utf-8")

    def mark_bus_in_use(self):
        (self.root / "bus" / "in-use").write_text("{}", encoding="utf-8")

    def starts(self):
        return [json.loads(path.read_text(encoding="utf-8")) for path in (self.root / "starts").glob("*.json")]

    def left(self):
        return list((self.root / "starts").glob("*.left"))

    def call(self, handler, params=None, session_id="chat-1"):
        return json.loads(handler(params or {}, session_id=session_id))

    def joined(self, session_id="chat-1"):
        self.mark_bus_in_use()
        agent_bus.join(session_id)
        return wait_until(lambda: agent_bus.bus_id_of(session_id))

    def threads_named(self, name):
        return [thread for thread in threading.enumerate() if thread.name == name]

    def join_threads(self):
        return self.threads_named(agent_bus.JOIN_THREAD_NAME)

    def wait_for_joins(self):
        wait_until(lambda: not self.join_threads())

    def install_cli_helper(self):
        cli = self.home / "cli" / "pushary-mcp"
        cli.parent.mkdir()
        shutil.copy2(self.helper, cli)
        return mock.patch.dict(os.environ, {"PATH": f"{cli.parent}:/usr/bin:/bin"})

    def queue(self, bus_id, message_id, **options):
        folder = self.root / "bus" / "queues" / bus_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{message_id}.json").write_text(json.dumps(queued_message(message_id, **options)), encoding="utf-8")

    def test_a_chat_joins_from_its_own_folder_with_a_clean_environment(self):
        self.joined()
        [start] = self.starts()
        self.assertEqual(start["cwd"], str(self.project))
        self.assertEqual(start["environment"]["PUSHARY_API_KEY"], "pk_test.key")
        self.assertNotIn("UNRELATED_SECRET", start["environment"])

    def test_two_chats_in_one_hermes_never_share_an_inbox(self):
        first = self.call(tools.pushary_bus_inbox, session_id="chat-1")
        second = self.call(tools.pushary_bus_inbox, session_id="chat-2")
        self.assertNotEqual(first["you"], second["you"])
        self.assertEqual(self.call(tools.pushary_bus_inbox, session_id="chat-1")["you"], first["you"])

    def test_a_computer_that_never_used_the_bus_starts_nothing(self):
        agent_bus.join("chat-1")
        self.assertNotIn("chat-1", agent_bus._chats)
        self.assertEqual(self.join_threads(), [])
        self.assertEqual(self.starts(), [])

    def test_send_passes_only_the_bus_fields(self):
        sent = self.call(tools.pushary_bus_send, {
            "to": "peer", "text": "hello", "kind": "reply", "in_reply_to": "m1", "approval_id": "a1", "surprise": True,
        })
        self.assertEqual(sent["tool"], "bus_send")
        self.assertEqual(sent["arguments"], {"to": "peer", "text": "hello", "kind": "reply", "inReplyTo": "m1", "approvalId": "a1"})

    def test_a_bus_that_is_off_says_so_and_is_not_retried_every_turn(self):
        self.configure_helper(off=True)
        self.mark_bus_in_use()
        agent_bus.join("chat-1")
        self.wait_for_joins()
        for _ in range(3):
            agent_bus.join("chat-1")
            self.wait_for_joins()
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.call(tools.pushary_bus_sessions), {"error": "The bus is off."})

    def test_a_missing_helper_or_the_off_switch_hides_the_tools(self):
        self.assertTrue(agent_bus.is_available())
        with mock.patch.dict(os.environ, {"PUSHARY_AGENT_BUS_OFF": "1"}):
            self.assertFalse(agent_bus.is_available())
            self.assertIn("error", self.call(tools.pushary_bus_sessions))
        self.helper.unlink()
        self.assertFalse(agent_bus.is_available())
        self.assertIn("error", self.call(tools.pushary_bus_sessions))
        self.assertEqual(self.starts(), [])

    def test_the_helper_next_to_the_recorded_cli_is_used_without_the_app(self):
        self.helper.unlink()
        installed = self.home / "cli"
        installed.mkdir()
        (installed / "pushary-transcript-register.js").write_text("", encoding="utf-8")
        (installed / "pushary-mcp.js").write_text("", encoding="utf-8")
        record = self.root / "hermes-history-helper.json"
        record.write_text(json.dumps({"version": 1, "command": [sys.executable, str(installed / "pushary-transcript-register.js")]}), encoding="utf-8")
        record.chmod(0o600)
        self.assertEqual(agent_bus.helper_commands()[0], [sys.executable, str(installed / "pushary-mcp.js")])

    def test_a_waiting_message_is_named_once_and_its_text_is_never_shown(self):
        bus_id = self.joined()
        self.assertIsNone(agent_bus.unread_notice("chat-1"))
        self.queue(bus_id, "m1")
        self.queue(bus_id, "m2")
        self.queue(bus_id, "m3", state="read")
        self.queue(bus_id, "m4", expires_in_seconds=-1)
        (self.root / "bus" / "queues" / bus_id / "torn.json").write_text("{", encoding="utf-8")
        notice = agent_bus.unread_notice("chat-1")
        self.assertIn("2 unread messages", notice)
        self.assertIn("not your user", notice)
        self.assertIn("pushary_bus_inbox", notice)
        self.assertNotIn("SECRET TEXT", notice)
        self.assertIsNone(agent_bus.unread_notice("chat-1"))
        self.queue(bus_id, "m5")
        self.assertIn("1 unread message ", agent_bus.unread_notice("chat-1"))

    def test_an_instruction_from_the_phone_and_a_waiting_message_reach_the_same_turn(self):
        bus_id = self.joined()
        self.queue(bus_id, "m1")
        with mock.patch.object(plugin.history, "start_history"), \
                mock.patch.object(api, "agent_event", return_value={"pendingCommand": "ship it"}):
            context = plugin._on_pre_llm_call(session_id="chat-1")["context"]
        self.assertIn("ship it", context)
        self.assertIn("1 unread message ", context)

    def test_a_subagent_uses_its_parents_place_on_the_bus(self):
        bus_id = self.joined()
        with mock.patch.object(plugin.history, "start_history"), mock.patch.object(api, "agent_event", return_value={}):
            self.assertIsNone(plugin._on_pre_llm_call(session_id="child", parent_session_id="chat-1", platform="subagent"))
        self.assertEqual(self.call(tools.pushary_bus_inbox, session_id="child")["you"], bus_id)
        self.assertEqual(len(self.starts()), 1)

    def test_a_finished_subagent_does_not_take_its_parent_off_the_bus(self):
        bus_id = self.joined()
        agent_bus.remember_subagent("child", "chat-1")
        agent_bus.leave("child")
        self.assertEqual(agent_bus.bus_id_of("chat-1"), bus_id)

    def test_a_finished_chat_leaves_the_bus(self):
        self.joined()
        agent_bus.leave("chat-1")
        wait_until(self.left)
        self.assertIsNone(agent_bus.bus_id_of("chat-1"))

    def test_a_helper_that_died_is_replaced_on_the_next_call(self):
        self.joined()
        [start] = self.starts()
        os.kill(start["pid"], 9)
        wait_until(lambda: agent_bus.bus_id_of("chat-1") is None)
        self.assertEqual(self.call(tools.pushary_bus_inbox)["tool"], "bus_inbox")
        self.assertEqual(len(self.starts()), 2)

    def test_a_silent_helper_gives_an_error_instead_of_hanging(self):
        self.configure_helper(silentTool="bus_inbox")
        with mock.patch.object(agent_bus, "CALL_TIMEOUT_SECONDS", 0.3):
            self.assertIn("did not answer", self.call(tools.pushary_bus_inbox)["error"])

    def test_the_longest_quiet_chat_makes_room_when_many_are_open(self):
        with mock.patch.object(agent_bus, "MAX_CHATS", 2):
            first = self.call(tools.pushary_bus_inbox, session_id="chat-1")["you"]
            self.call(tools.pushary_bus_inbox, session_id="chat-2")
            self.call(tools.pushary_bus_inbox, session_id="chat-1")
            self.call(tools.pushary_bus_inbox, session_id="chat-3")
            self.assertEqual(agent_bus.bus_id_of("chat-1"), first)
            self.assertIsNone(agent_bus.bus_id_of("chat-2"))
            wait_until(self.left)
            self.assertEqual(len(self.left()), 1)

    def test_many_chats_on_a_bus_that_is_off_start_one_helper_each(self):
        self.configure_helper(off=True)
        self.mark_bus_in_use()
        with mock.patch.object(agent_bus, "MAX_CHATS", 2):
            for _ in range(2):
                for chat in ("chat-1", "chat-2", "chat-3"):
                    agent_bus.join(chat)
                    self.wait_for_joins()
        self.assertEqual(len(self.starts()), 3)

    def test_a_chat_that_recovered_from_a_failed_join_counts_as_active_again(self):
        self.configure_helper(off=True)
        self.mark_bus_in_use()
        agent_bus.join("chat-1")
        self.wait_for_joins()
        self.configure_helper()
        with mock.patch.object(agent_bus, "MAX_CHATS", 2):
            bus_id = self.call(tools.pushary_bus_inbox, session_id="chat-1")["you"]
            self.call(tools.pushary_bus_inbox, session_id="chat-2")
            agent_bus.join("chat-1")
            self.call(tools.pushary_bus_inbox, session_id="chat-3")
            self.assertEqual(agent_bus.bus_id_of("chat-1"), bus_id)
            self.assertIsNone(agent_bus.bus_id_of("chat-2"))

    def test_a_helper_that_did_not_answer_is_replaced_on_the_next_call(self):
        self.configure_helper(silentTool="bus_inbox")
        with mock.patch.object(agent_bus, "CALL_TIMEOUT_SECONDS", 1):
            self.assertIn("did not answer", self.call(tools.pushary_bus_inbox)["error"])
        self.configure_helper()
        self.assertEqual(self.call(tools.pushary_bus_inbox)["tool"], "bus_inbox")
        self.assertEqual(len(self.starts()), 2)

    def test_a_chat_in_the_middle_of_a_call_never_makes_room(self):
        self.configure_helper(silentTool="bus_send")
        answers = []
        with mock.patch.object(agent_bus, "MAX_CHATS", 1), mock.patch.object(agent_bus, "CALL_TIMEOUT_SECONDS", 2):
            sending = threading.Thread(target=lambda: answers.append(self.call(tools.pushary_bus_send, {"to": "p", "text": "x"})))
            sending.start()
            wait_until(lambda: agent_bus.bus_id_of("chat-1"))
            self.assertIn("busy", self.call(tools.pushary_bus_inbox, session_id="chat-2")["error"])
            sending.join()
        self.assertIn("did not answer", answers[0]["error"])

    def test_a_chat_that_only_joins_does_not_push_out_one_with_unread_messages(self):
        with mock.patch.object(agent_bus, "MAX_CHATS", 1):
            bus_id = self.joined()
            self.queue(bus_id, "m1")
            agent_bus.join("chat-2")
            self.wait_for_joins()
            self.assertEqual(agent_bus.bus_id_of("chat-1"), bus_id)
            self.assertIsNone(agent_bus.bus_id_of("chat-2"))

    def test_the_cli_helper_takes_over_when_the_app_is_gone(self):
        with self.install_cli_helper():
            self.helper.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            self.assertEqual(self.call(tools.pushary_bus_inbox)["tool"], "bus_inbox")

    def test_a_bus_that_is_off_is_not_asked_twice(self):
        self.configure_helper(off=True)
        with self.install_cli_helper():
            self.assertEqual(self.call(tools.pushary_bus_sessions), {"error": "The bus is off."})
        self.assertEqual(len(self.starts()), 1)

    def test_joining_in_the_background_uses_the_key_of_the_profile_that_asked(self):
        key = contextvars.ContextVar("key", default="pk_other.key")
        key.set("pk_profile.key")
        with mock.patch.object(api, "_configured_key", side_effect=key.get):
            self.joined()
        self.assertEqual(self.starts()[0]["environment"]["PUSHARY_API_KEY"], "pk_profile.key")

    def test_the_proxy_settings_reach_the_helper(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.test:8080", "NODE_EXTRA_CA_CERTS": "/ca.pem"}):
            self.joined()
        environment = self.starts()[0]["environment"]
        self.assertEqual((environment["HTTPS_PROXY"], environment["NODE_EXTRA_CA_CERTS"]), ("http://proxy.test:8080", "/ca.pem"))

    def test_a_text_over_the_limit_is_refused_before_a_helper_starts(self):
        self.assertIn("16384", self.call(tools.pushary_bus_send, {"to": "p", "text": "é" * 8193})["error"])
        self.assertEqual(self.starts(), [])

    def test_leaving_ends_a_helper_that_no_longer_reads(self):
        self.configure_helper(stopsReading=True)
        self.joined()
        helper = agent_bus._chats["chat-1"].helper
        with mock.patch.object(agent_bus, "LEAVE_TIMEOUT_SECONDS", 0.3):
            writer = threading.Thread(target=lambda: self.assertRaises(agent_bus.BusError, helper.call, "bus_send", {"text": "x" * 400_000}), daemon=True)
            writer.start()
            time.sleep(0.2)
            agent_bus.leave("chat-1")
            wait_until(lambda: helper._process.poll() is not None)
        writer.join(WAIT_SECONDS)
        self.assertFalse(writer.is_alive())

    def test_a_subagent_that_outlives_its_parent_does_not_bring_the_parent_back(self):
        self.joined()
        agent_bus.remember_subagent("child", "chat-1")
        agent_bus.leave("chat-1")
        self.call(tools.pushary_bus_inbox, session_id="child")
        self.assertNotIn("chat-1", agent_bus._chats)
        agent_bus.leave("child")
        self.assertEqual(dict(agent_bus._chats), {})

    def test_the_off_switch_reads_the_same_values_as_the_cli(self):
        for value, off in (("", False), ("0", False), ("1", True), ("false", True)):
            with mock.patch.dict(os.environ, {"PUSHARY_AGENT_BUS_OFF": value}):
                self.assertEqual(agent_bus.is_available(), not off, value)

    def test_a_call_without_a_chat_is_refused(self):
        with mock.patch.object(plugin.identity, "session_id", return_value=None):
            self.assertIn("error", json.loads(tools.pushary_bus_sessions({})))


@unittest.skipUnless(os.name == "nt", "cmd.exe looks in the current folder before PATH")
class WindowsAgentBusTests(unittest.TestCase):
    def test_windows_a_node_in_the_project_never_starts_as_the_bus_helper(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "the npm shim needs Node on PATH")
        with tempfile.TemporaryDirectory(prefix="pushary npm ") as npm, tempfile.TemporaryDirectory(prefix="hermes project ") as project, \
                tempfile.TemporaryDirectory(prefix="pushary home ") as home:
            ran, planted = Path(npm, "real-node-ran"), Path(npm, "planted-node-ran")
            Path(npm, "helper.js").write_text(f"require('node:fs').writeFileSync({json.dumps(str(ran))}, '')\n", encoding="utf-8")
            Path(npm, "pushary-mcp.cmd").write_text('@ECHO off\nnode "%~dp0helper.js" %*\n', encoding="utf-8")
            Path(project, "node.cmd").write_text(f'@ECHO off\ntype nul > "{planted}"\n', encoding="utf-8")
            system = Path(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
            environment = {"PATH": os.pathsep.join([npm, str(Path(node).parent), str(system)]), "PATHEXT": ".COM;.EXE;.BAT;.CMD", "USERPROFILE": home}
            with mock.patch.dict(os.environ, environment), \
                    mock.patch.object(api, "_configured_key", return_value="pk_test.key"), \
                    mock.patch.object(agent_bus, "_session_folder", return_value=project):
                self.assertRaises(agent_bus.BusError, agent_bus._start_helper)
            self.assertTrue(ran.exists(), "the npm helper ran")
            self.assertFalse(planted.exists(), "cmd.exe ran the node planted in the project")


if __name__ == "__main__":
    unittest.main()
