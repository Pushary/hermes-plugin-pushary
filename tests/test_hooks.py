import contextvars
import http.server
import json
import os
import threading
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import pushary_plugin as plugin
from pushary_plugin import agent_bus, api, approval, gate, history, host, identity, installation, tools, turn_origin, turn_result

REAL_GATE_BUDGET = host.gate_budget_seconds
TEST_GATE_BUDGET_SECONDS = 0.3
CLOCK_ROUNDING_SECONDS = 0.001
SANDBOX_HERMES_HOME = tempfile.TemporaryDirectory(prefix="pushary-hermes-home-")


SANDBOX_HISTORY = mock.patch.object(history, "_history_root", return_value=Path(SANDBOX_HERMES_HOME.name) / "hermes-history")
NO_INSTALLED_HISTORY_HELPER = mock.patch.object(history, "_authorized_command", return_value=None)


def setUpModule():
    os.environ["HERMES_HOME"] = SANDBOX_HERMES_HOME.name
    SANDBOX_HISTORY.start()
    NO_INSTALLED_HISTORY_HELPER.start()


def tearDownModule():
    NO_INSTALLED_HISTORY_HELPER.stop()
    SANDBOX_HISTORY.stop()
    os.environ.pop("HERMES_HOME", None)
    SANDBOX_HERMES_HOME.cleanup()


class FakeCtx:
    def __init__(self):
        self.tools = []
        self.hooks = []
        self.skills = []
        self.transport = None
        self.section = None

    def register_tool(self, name, toolset, schema, handler, description="", check_fn=None):
        self.tools.append((name, schema, handler))

    def register_hook(self, hook_name, callback):
        self.hooks.append(hook_name)

    def register_skill(self, name, path):
        self.skills.append(name)

    def register_approval_transport(self, name, present_fn):
        self.transport = (name, present_fn)

    def register_system_prompt_section(self, id, content, **kwargs):
        self.section = (id, content)


class LegacyCtx(FakeCtx):
    def register_approval_transport(self, name, present_fn):
        raise AttributeError("older Hermes")

    def register_system_prompt_section(self, id, content, **kwargs):
        raise AttributeError("older Hermes")


class FakeRequest:
    def __init__(self, allowed=("once", "session", "always", "deny"), timeout_seconds=300):
        self.command = "rm -rf build && git push --force origin main"
        self.description = "Deletes a directory and force-pushes"
        self.pattern_key = "destructive:rm"
        self.pattern_keys = ("destructive:rm",)
        self.surface = "cli"
        self.timeout_seconds = timeout_seconds
        self.allowed_choices = allowed
        self.responded = None
        self.request_id = "request-1"

    def respond(self, choice):
        self.responded = choice
        return choice


def reset_state():
    turn_origin.remember_host(None)
    turn_result._sessions_between_turns.clear()
    plugin._session_totals.update(tools=0, errors=0)
    plugin._last_turn.update(completed=False, interrupted=False)
    plugin._plugin_activity.update(attempted=True)
    identity.forget_session()
    gate._questions.clear()
    gate._ended_turns.clear()
    turn_result._results.clear()


class _FakePushary:
    def __init__(self, reply):
        self.reply = reply
        self.ask_delay, self.wait_delay = 0, 0.02
        self.asked, self.cancelled, self.sessions, self.cancel_sessions, self.answers = [], [], [], [], {}

    def __enter__(self):
        self._patch = mock.patch.multiple(
            api, ask_user=self._ask, wait_for_answer=self._wait, cancel_question=self._cancel)
        self._patch.start()
        return self

    def __exit__(self, *_):
        self._patch.stop()

    def _ask(self, question, **fields):
        time.sleep(self.ask_delay)
        correlation_id = f"c{len(self.asked) + 1}"
        self.asked.append(correlation_id)
        self.sessions.append(identity.session_id())
        return {"correlationId": correlation_id, **self.reply, **self._answer(correlation_id, {})}

    def _answer(self, correlation_id, otherwise):
        answer = self.answers.get(correlation_id, otherwise)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _wait(self, correlation_id, timeout_ms):
        time.sleep(self.wait_delay)
        return self._answer(correlation_id, PreToolCallTest.PENDING)

    def _cancel(self, correlation_id):
        self.cancelled.append(correlation_id)
        self.cancel_sessions.append(identity.session_id())
        return {"cancelled": True}

    def _eventually(self, condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert condition()

    def wait_until_asked(self):
        self._eventually(lambda: self.asked)

    def wait_until_cancelled(self, correlation_id):
        self._eventually(lambda: correlation_id in self.cancelled)


class RegistrationTest(unittest.TestCase):
    def setUp(self):
        reset_state()

    def test_every_tool_schema_matches_its_registered_name(self):
        ctx = FakeCtx()
        plugin.register(ctx)
        for name, schema, handler in ctx.tools:
            self.assertEqual(name, schema["name"])
            self.assertTrue(callable(handler))

    def test_registers_the_hooks_the_host_declares_valid(self):
        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertEqual(
            ctx.hooks,
            ["pre_llm_call", "post_llm_call", "pre_tool_call", "post_tool_call", "on_session_start",
             "on_session_end", "on_session_finalize", "pre_approval_request", "post_approval_response"],
        )

    def test_registers_the_approval_transport_and_prompt_section(self):
        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertEqual(ctx.transport[0], "pushary")
        self.assertEqual(ctx.section[0], plugin.SYSTEM_PROMPT_SECTION_ID)
        self.assertLessEqual(len(ctx.section[1]), 4000)

    def test_loads_against_a_host_without_the_newer_registration_apis(self):
        ctx = LegacyCtx()
        plugin.register(ctx)
        self.assertIsNone(ctx.transport)
        self.assertEqual(len(ctx.tools), len(plugin.TOOL_REGISTRATIONS) + len(plugin.BUS_TOOL_REGISTRATIONS))


class GateBudgetTest(unittest.TestCase):
    """Clamping is only correct against a host that bounds the callback.

    Pinned here rather than inherited from whatever Hermes happens to be on the
    machine running the suite, because both generations are live: the timeout
    arrived after 0.20.5, and on 0.20.5 the full window is the right answer.
    """

    def setUp(self):
        bounded = mock.patch.object(host, "bounds_pre_tool_call", return_value=True)
        bounded.start()
        self.addCleanup(bounded.stop)

    def test_default_request_fits_inside_the_default_hook_timeout(self):
        with mock.patch.object(host, "_config", return_value={}):
            self.assertEqual(host.hook_callback_timeout_seconds(), 30.0)
            budget = host.gate_budget_seconds(55.0)
        self.assertLess(budget, 30.0)
        self.assertEqual(budget, 25.0)

    def test_the_wait_always_ends_before_the_host_limit(self):
        for limit, budget in ((30, 25), (10, 5), (5, 2.5), (1, 0.5)):
            with mock.patch.object(host, "_config", return_value={"plugins": {"hook_callback_timeout": limit}}):
                self.assertEqual(host.gate_budget_seconds(55), budget)

    def test_a_shorter_requested_wait_is_used_whole(self):
        with mock.patch.object(host, "_config", return_value={}):
            self.assertEqual(host.gate_budget_seconds(10), 10)

    def test_a_raised_host_timeout_raises_the_budget(self):
        config = {"plugins": {"hook_callback_timeout": 120}}
        with mock.patch.object(host, "_config", return_value=config):
            self.assertEqual(host.gate_budget_seconds(55.0), 55.0)

    def test_a_disabled_host_timeout_allows_the_full_window(self):
        config = {"plugins": {"hook_callback_timeout": 0}}
        with mock.patch.object(host, "_config", return_value=config):
            self.assertEqual(host.gate_budget_seconds(55.0), 55.0)

    def test_a_lowered_host_timeout_shrinks_the_budget(self):
        config = {"plugins": {"hook_callback_timeout": 10}}
        with mock.patch.object(host, "_config", return_value=config):
            self.assertEqual(host.gate_budget_seconds(55.0), 5.0)

    def test_unreadable_config_falls_back_to_the_documented_default(self):
        config = {"plugins": {"hook_callback_timeout": "not a number"}}
        with mock.patch.object(host, "_config", return_value=config):
            self.assertEqual(host.hook_callback_timeout_seconds(), 30.0)

    def test_a_host_that_never_cuts_the_hook_off_gets_the_whole_window(self):
        with mock.patch.object(host, "bounds_pre_tool_call", return_value=False), \
                mock.patch.object(host, "_config", return_value={}):
            self.assertEqual(host.gate_budget_seconds(55.0), host.GATE_MAX_SECONDS)

    def test_an_unreadable_host_is_assumed_to_bound_the_hook(self):
        with mock.patch.dict("sys.modules", {"hermes_cli": None}):
            self.assertTrue(host.bounds_pre_tool_call())

    def test_selected_transport_is_read_from_hermes_config(self):
        config = {"security": {"approval": {"transport": "Pushary"}}}
        with mock.patch.object(host, "_config", return_value=config):
            self.assertTrue(host.pushary_is_selected_transport())
        with mock.patch.object(host, "_config", return_value={}):
            self.assertFalse(host.pushary_is_selected_transport())


class PreToolCallTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        os.environ["PUSHARY_GATE_TOOLS"] = "terminal,write_file"
        os.environ.pop("PUSHARY_GATE_TIMEOUT_MS", None)
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)
        self.addCleanup(os.environ.pop, "PUSHARY_GATE_TOOLS", None)

        budget = mock.patch.object(host, "gate_budget_seconds", return_value=TEST_GATE_BUDGET_SECONDS)
        budget.start()
        self.addCleanup(budget.stop)
        plugin._known_gated_tools.clear()

    def _enter(self, fake):
        fake.__enter__()
        self.addCleanup(fake.__exit__)
        return fake

    def _ask(self, response):
        captured = {}

        def fake_ask(question, **fields):
            captured.update(fields)
            return {"correlationId": "c1", **response}

        return captured, fake_ask

    def test_ungated_and_pushary_tools_are_never_gated(self):
        self.assertIsNone(plugin._on_pre_tool_call(tool_name="read_file", args={}))
        self.assertIsNone(plugin._on_pre_tool_call(tool_name="pushary_ask", args={}))

    def test_no_gate_tools_configured_means_no_opinion(self):
        os.environ["PUSHARY_GATE_TOOLS"] = ""
        self.assertIsNone(plugin._on_pre_tool_call(tool_name="terminal", args={}))

    def test_the_gate_returns_inside_the_host_limit_however_slow_pushary_is(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_ask(question, **fields):
            release.wait(10)
            return {"correlationId": "c1", **self.PENDING}

        for limit in (1, 1.5):
            config = {"plugins": {"hook_callback_timeout": limit}}
            with self.subTest(limit), mock.patch.object(api, "ask_user", slow_ask), \
                    mock.patch.object(host, "bounds_pre_tool_call", return_value=True), \
                    mock.patch.object(host, "gate_budget_seconds", REAL_GATE_BUDGET), \
                    mock.patch.object(host, "_config", return_value=config):
                started = time.monotonic()
                result = self._gated({"command": str(limit)})
                self.assertLess(time.monotonic() - started, limit)
            self.assertIn("exactly the same arguments", result["message"])

    def test_the_question_is_created_without_holding_the_request_open(self):
        captured, fake_ask = self._ask({"answered": True, "value": "yes"})
        with mock.patch.object(api, "ask_user", fake_ask):
            plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertFalse(captured["wait"])
        self.assertEqual(captured["create_timeout_seconds"], gate.CREATE_TIMEOUT_SECONDS)

    def test_the_question_names_when_the_gate_stops_waiting_live(self):
        captured, fake_ask = self._ask({"answered": True, "value": "yes"})
        before = time.time()
        with mock.patch.object(api, "ask_user", fake_ask):
            plugin._on_pre_tool_call(tool_name="terminal", args={})
        after = time.time()
        call_window_ends_at = captured["call_window_ends_at"]
        self.assertTrue(call_window_ends_at.endswith("Z"))
        ends = datetime.fromisoformat(call_window_ends_at.replace("Z", "+00:00")).timestamp()
        self.assertGreaterEqual(ends, before)
        self.assertLessEqual(ends, after + TEST_GATE_BUDGET_SECONDS + CLOCK_ROUNDING_SECONDS)

    def test_the_live_wait_end_is_the_budget_after_now_in_utc(self):
        self.assertEqual(gate.live_wait_end(0.0, 30.0), "1970-01-01T00:00:30.000Z")
        self.assertEqual(gate.live_wait_end(1_765_500_000.25, 25.5), "2025-12-12T00:40:25.750Z")
        self.assertEqual(gate.live_wait_end(10.0, -5.0), "1970-01-01T00:00:10.000Z")

    def test_an_approval_lets_the_tool_run(self):
        _, fake_ask = self._ask({"answered": True, "value": "yes"})
        with mock.patch.object(api, "ask_user", fake_ask):
            self.assertIsNone(plugin._on_pre_tool_call(tool_name="terminal", args={}))

    def test_a_denial_blocks_and_tells_the_agent_not_to_retry(self):
        _, fake_ask = self._ask({"answered": True, "value": "no"})
        with mock.patch.object(api, "ask_user", fake_ask):
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result, {"action": "block", "message": gate.USER_DENIED_REASON})
        self.assertEqual(
            gate.USER_DENIED_REASON,
            "The user denied this in Pushary. Do not retry it or work around it; ask the user what to do instead.",
        )

    def test_a_denial_with_a_note_passes_the_note_to_the_agent(self):
        _, fake_ask = self._ask({"answered": True, "value": "no", "note": "  use the staging database instead  "})
        with mock.patch.object(api, "ask_user", fake_ask):
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result, {"action": "block", "message": "Denied from your phone: use the staging database instead"})

    def test_a_teammate_or_slack_denial_names_who_said_no(self):
        cases = [
            ({"denier": "a_teammate"}, gate.TEAMMATE_DENIED_REASON),
            ({"denier": "slack"}, gate.SLACK_DENIED_REASON),
            ({"denier": "slack", "note": "wait for the freeze"}, "Denied in Slack: wait for the freeze"),
            ({"denier": "a_teammate", "note": "use staging"}, "Denied by a teammate: use staging"),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra):
                _, fake_ask = self._ask({"answered": True, "value": "no", **extra})
                with mock.patch.object(api, "ask_user", fake_ask):
                    result = plugin._on_pre_tool_call(tool_name="terminal", args={})
                self.assertEqual(result, {"action": "block", "message": expected})

    def test_an_unknown_denier_reads_as_the_users_no(self):
        for denier in ("a_robot", 7, None, ["slack"]):
            with self.subTest(denier=denier):
                _, fake_ask = self._ask({"answered": True, "value": "no", "denier": denier})
                with mock.patch.object(api, "ask_user", fake_ask):
                    result = plugin._on_pre_tool_call(tool_name="terminal", args={})
                self.assertEqual(result["message"], gate.USER_DENIED_REASON)

    def test_a_denial_with_a_blank_note_reads_as_a_plain_no(self):
        _, fake_ask = self._ask({"answered": True, "value": "no", "note": "   "})
        with mock.patch.object(api, "ask_user", fake_ask):
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result["message"], gate.USER_DENIED_REASON)

    def test_a_typed_refusal_is_passed_to_the_agent(self):
        _, fake_ask = self._ask({"answered": True, "value": "not until the tests pass"})
        with mock.patch.object(api, "ask_user", fake_ask):
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result["message"], "Denied from your phone: not until the tests pass")

    def test_no_answer_blocks(self):
        _, fake_ask = self._ask({"answered": False, "timedOut": True})
        with mock.patch.object(api, "ask_user", fake_ask), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": True}):
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result["action"], "block")

    def test_no_connected_device_says_so_instead_of_reading_as_a_refusal(self):
        _, fake_ask = self._ask({
            "answered": False,
            "noDevices": True,
            "nextAction": "ask_in_current_client",
            "handoffAction": "cancel_then_ask_in_current_client",
        })
        with mock.patch.object(api, "ask_user", fake_ask), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": True}) as cancel:
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result["action"], "block")
        self.assertIn("no phone, browser, or Slack channel is connected", result["message"])
        cancel.assert_called_once_with("c1")

    def test_a_stop_handoff_never_reopens_the_question(self):
        _, fake_ask = self._ask({
            "answered": False,
            "handoffAction": "cancel_then_ask_in_current_client",
        })
        with mock.patch.object(api, "ask_user", fake_ask), \
                mock.patch.object(api, "cancel_question", return_value={"handoffAction": "stop"}), \
                mock.patch.object(api, "wait_for_answer", side_effect=AssertionError("must not re-poll")):
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result["action"], "block")

    def test_an_answer_that_wins_the_cancel_race_is_honored(self):
        _, fake_ask = self._ask({
            "answered": False,
            "handoffAction": "cancel_then_ask_in_current_client",
        })
        with mock.patch.object(api, "ask_user", fake_ask), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": False}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "yes"}):
            self.assertIsNone(plugin._on_pre_tool_call(tool_name="terminal", args={}))

    def test_a_missing_api_key_blocks_rather_than_calling_pushary(self):
        os.environ.pop("PUSHARY_API_KEY")
        with mock.patch.object(api, "ask_user", side_effect=AssertionError("must not call")):
            result = plugin._on_pre_tool_call(tool_name="terminal", args={})
        self.assertEqual(result["action"], "block")

    def test_the_phone_is_asked_even_when_pushary_is_the_approval_transport(self):
        config = {"security": {"approval": {"transport": "pushary"}}}
        _, fake_ask = self._ask({"answered": True, "value": "yes"})
        with mock.patch.object(host, "_config", return_value=config), \
                mock.patch.object(api, "ask_user", side_effect=fake_ask) as ask:
            self.assertIsNone(plugin._on_pre_tool_call(tool_name="terminal", args={"command": "ls"}))
        self.assertEqual(ask.call_count, 1)

    PENDING = {"answered": False, "status": "pending", "nextAction": "wait_for_answer"}
    APPROVED = {"answered": True, "value": "yes"}
    REFUSED = {"answered": True, "value": "no"}

    def _gated(self, args=None, session="s1", tool="terminal", turn=None):
        return plugin._on_pre_tool_call(
            tool_name=tool, args=args or {"command": "deploy"}, session_id=session, turn_id=turn)

    def _pushary(self, reply=None):
        return self._enter(_FakePushary(reply or self.PENDING))

    def test_an_unanswered_call_is_asked_once_and_the_same_call_collects_the_answer(self):
        pushary = self._pushary()
        first = self._gated()
        self.assertIn("exactly the same arguments", first["message"])
        self.assertEqual(self._gated()["action"], "block")
        pushary.answers["c1"] = self.APPROVED
        self.assertIsNone(self._gated())
        self.assertEqual((pushary.asked, pushary.cancelled), (["c1"], []))

    def test_an_answer_that_arrives_while_nobody_waits_is_collected_by_the_retry(self):
        pushary = self._pushary()
        pushary.ask_delay = 0.5
        self.assertIn("exactly the same arguments", self._gated()["message"])
        pushary.answers["c1"] = self.APPROVED
        time.sleep(0.6)
        self.assertIsNone(self._gated())
        self.assertEqual(pushary.asked, ["c1"])

    STOPPED = {"answered": False, "status": "cancelled", "handoffAction": "stop"}

    def _held_after_a_read_nobody_waited_for(self, answer, held):
        pushary = self._pushary()
        self._gated()
        pushary.answers["c1"] = answer
        pushary.wait_delay = 0.6
        self.assertIn("exactly the same arguments", self._gated()["message"])
        question = gate._questions[0]
        pushary._eventually(lambda: question.outcome == held and question.step_finished.is_set())
        pushary.wait_delay = 0.02
        return pushary

    def test_an_approval_held_longer_than_its_reuse_time_is_refused_once_the_session_is_stopped(self):
        with mock.patch.object(gate, "APPROVAL_REUSE_SECONDS", 0):
            pushary = self._held_after_a_read_nobody_waited_for(self.APPROVED, gate.ALLOWED)
            pushary.answers["c1"] = self.STOPPED
            result = self._gated()
        self.assertIsNotNone(result)
        self.assertIn("was not obtained", result["message"])
        self.assertEqual((pushary.asked, pushary.cancelled, gate._questions), (["c1"], [], []))

    def test_an_approval_held_across_a_computer_sleep_is_read_again(self):
        pushary = self._held_after_a_read_nobody_waited_for(self.APPROVED, gate.ALLOWED)
        pushary.answers["c1"] = self.STOPPED
        asleep = gate.APPROVAL_REUSE_SECONDS + 1
        real = time.time
        with mock.patch.object(gate.time, "time", side_effect=lambda: real() + asleep):
            result = self._gated()
        self.assertIsNotNone(result)

    def test_a_held_approval_waits_until_pushary_can_be_read_again(self):
        with mock.patch.object(gate, "APPROVAL_REUSE_SECONDS", 0):
            pushary = self._held_after_a_read_nobody_waited_for(self.APPROVED, gate.ALLOWED)
            for failure in (RuntimeError("offline"), {"answered": False, "status": "unavailable", "handoffAction": "stop"}):
                pushary.answers["c1"] = failure
                result = self._gated()
                self.assertIsNotNone(result)
                self.assertIn("exactly the same arguments", result["message"])
            pushary.answers["c1"] = self.APPROVED
            self.assertIsNone(self._gated())
        self.assertEqual((pushary.asked, pushary.cancelled), (["c1"], []))

    def test_an_approval_from_a_read_an_earlier_call_started_is_read_again(self):
        with mock.patch.object(gate, "APPROVAL_REUSE_SECONDS", 0):
            pushary = self._pushary()
            self._gated()
            reads, reply = [], threading.Event()
            self.addCleanup(reply.set)

            def slow_first_read(correlation_id, timeout_ms):
                reads.append(correlation_id)
                if len(reads) == 1:
                    reply.wait(5)
                    return self.APPROVED
                return self.STOPPED

            with mock.patch.object(api, "wait_for_answer", slow_first_read):
                self.assertIn("exactly the same arguments", self._gated()["message"])
                threading.Timer(0.1, reply.set).start()
                result = self._gated()
        self.assertIsNotNone(result)
        self.assertIn("was not obtained", result["message"])
        self.assertEqual((len(reads), pushary.asked), (2, ["c1"]))

    def test_an_old_approval_that_lands_as_the_wait_ends_is_left_for_the_next_call(self):
        question = gate.Question(gate.gated_call("s1", "t1", "terminal", {"command": "deploy"}))
        gate._questions.append(question)
        question.claimed_at = question.read_monotonic + 1
        question.outcome = gate.ALLOWED
        with mock.patch.object(gate, "APPROVAL_REUSE_SECONDS", 0):
            self.assertEqual(gate._collect(question), gate.WAITING)
        self.assertEqual((gate._questions, question.claimed), ([question], False))

    def test_an_approval_read_moments_ago_is_used_when_every_read_outlasts_the_call(self):
        pushary = self._held_after_a_read_nobody_waited_for(self.APPROVED, gate.ALLOWED)
        pushary.wait_delay = 0.6
        self.assertIsNone(self._gated())

    def test_a_refusal_nobody_collected_is_final(self):
        with mock.patch.object(gate, "APPROVAL_REUSE_SECONDS", 0):
            pushary = self._held_after_a_read_nobody_waited_for(self.REFUSED, gate.DENIED)
            pushary.answers["c1"] = self.APPROVED
            result = self._gated()
        self.assertIsNotNone(result)
        self.assertEqual(result["message"], gate.USER_DENIED_REASON)
        self.assertEqual(pushary.asked, ["c1"])

    def test_one_answer_allows_one_call(self):
        pushary = self._pushary()
        self._gated()
        pushary.answers.update(c1=self.APPROVED, c2=self.REFUSED)
        self.assertIsNone(self._gated())
        self.assertEqual(self._gated()["message"], gate.USER_DENIED_REASON)
        self.assertEqual(pushary.asked, ["c1", "c2"])

    def test_parallel_identical_calls_never_share_an_answer(self):
        pushary = self._pushary()
        pushary.answers.update(c1=self.APPROVED, c2=self.REFUSED)
        barrier, results = threading.Barrier(2), []

        def call():
            barrier.wait()
            results.append(self._gated())

        threads = [threading.Thread(target=call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(sorted(pushary.asked), ["c1", "c2"])
        self.assertEqual(sorted(result is None for result in results), [False, True])

    def test_an_answer_never_covers_another_call_tool_session_turn_or_profile(self):
        others = ({"args": {"command": "deploy --force"}}, {"args": {"command": object()}}, {"tool": "write_file"},
                  {"session": "s2"}, {"turn": "t2"})
        for other in others:
            with self.subTest(other):
                gate._questions.clear()
                pushary = self._pushary()
                self._gated(**({"args": {"command": object()}} if "args" in other else {}))
                pushary.answers.update(c1=self.APPROVED, c2=self.REFUSED)
                self.assertEqual(self._gated(**other)["message"], gate.USER_DENIED_REASON)
        gate._questions.clear()
        pushary = self._pushary()
        self._gated()
        pushary.answers.update(c1=self.APPROVED, c2=self.REFUSED)
        with mock.patch.object(installation, "hermes_home", return_value=Path("/another/profile")):
            self.assertEqual(self._gated()["message"], gate.USER_DENIED_REASON)

    def test_a_call_without_a_session_is_never_matched_to_another_call(self):
        pushary = self._pushary()
        self.assertIn("was not obtained", self._gated(session=None)["message"])
        pushary.wait_until_cancelled("c1")
        pushary.answers.update(c1=self.APPROVED, c2=self.REFUSED)
        self.assertEqual(self._gated(session=None)["message"], gate.USER_DENIED_REASON)

    def test_the_question_names_the_session_that_raised_it(self):
        pushary = self._pushary(self.APPROVED)
        identity.remember_session("another")
        with mock.patch.object(identity, "remember_session"):
            self._gated(session="s1")
            self._gated(session=None)
        self.assertEqual(pushary.sessions, ["s1", None])

    def test_an_answer_after_the_window_never_allows(self):
        for clock in ("monotonic", "time"):
            with self.subTest(clock):
                gate._questions.clear()
                pushary = self._pushary()
                self._gated()
                pushary.answers["c1"] = self.APPROVED
                real = getattr(time, clock)
                with mock.patch.object(gate.time, clock, side_effect=lambda: real() + gate.ANSWER_WINDOW_SECONDS + 1):
                    self.assertIn("was not obtained", self._gated()["message"])
                pushary.wait_until_cancelled("c1")
                self.assertEqual(gate._questions, [])

    def test_an_approval_that_lands_after_the_window_during_a_wait_never_allows(self):
        pushary = self._pushary()

        def late(correlation_id, timeout_ms):
            time.sleep(0.2)
            return self.APPROVED

        with mock.patch.object(gate, "ANSWER_WINDOW_SECONDS", 0.1), mock.patch.object(api, "wait_for_answer", late):
            self.assertIn("was not obtained", self._gated()["message"])
        pushary.wait_until_cancelled("c1")

    def test_a_hand_back_wins_over_an_instruction_to_keep_waiting(self):
        pushary = self._pushary({**self.PENDING, "handoffAction": "cancel_then_ask_in_current_client"})
        self.assertIn("change the mode", self._gated()["message"])
        self.assertEqual(pushary.cancelled, ["c1"])

    def test_only_pusharys_own_approvals_keep_a_requester_and_only_until_answered(self):
        plugin._on_pre_approval_request(surface="cli", request_id="r0", session_id="s1")
        plugin._on_pre_approval_request(surface=plugin.PUSHARY_TRANSPORT_SURFACE, request_id="r1", session_id="s1")
        self.assertEqual(list(approval._requesters), ["r1"])
        plugin._on_post_approval_response(choice="deny", surface=plugin.PUSHARY_TRANSPORT_SURFACE, request_id="r1")
        self.assertEqual(list(approval._requesters), [])

    def test_a_question_nobody_collects_is_withdrawn_at_the_next_gated_call(self):
        pushary = self._pushary()
        self._gated()
        gate._questions[0].opened_monotonic -= gate.ANSWER_WINDOW_SECONDS
        pushary.answers["c2"] = self.REFUSED
        self._gated({"command": "other"})
        pushary.wait_until_cancelled("c1")

    def test_a_lost_connection_while_waiting_never_allows_and_keeps_the_question(self):
        pushary = self._pushary()
        self._gated()
        for failure in ({"error": "offline"}, RuntimeError("offline")):
            pushary.answers["c1"] = failure
            started = time.monotonic()
            self.assertIn("exactly the same arguments", self._gated()["message"])
            self.assertGreater(time.monotonic() - started, 0.2)
        pushary.answers["c1"] = self.REFUSED
        self.assertEqual(self._gated()["message"], gate.USER_DENIED_REASON)
        self.assertEqual(pushary.asked, ["c1"])

    def test_a_question_that_could_not_be_created_blocks(self):
        for failure in ({"error": "offline"}, {"answered": True, "value": "yes", "correlationId": ""},
                        {"error": "offline", "correlationId": "c1", "answered": True, "value": "yes"}):
            with self.subTest(failure), mock.patch.object(api, "ask_user", return_value=failure):
                self.assertIn("was not obtained", self._gated()["message"])
        with mock.patch.object(api, "ask_user", side_effect=RuntimeError("boom")):
            self.assertIn("was not obtained", self._gated()["message"])
        with mock.patch.object(gate, "decide", side_effect=RuntimeError("boom")):
            self.assertIn("was not obtained", self._gated()["message"])

    def test_a_stop_while_waiting_blocks_without_cancelling(self):
        pushary = self._pushary()
        self._gated()
        pushary.answers["c1"] = {"answered": False, "status": "cancelled", "handoffAction": "stop"}
        self.assertIn("was not obtained", self._gated()["message"])
        self.assertEqual((pushary.cancelled, gate._questions), ([], []))

    def test_a_mode_that_does_not_ask_the_phone_says_how_to_unlock_the_tool(self):
        self._pushary({"answered": False, "status": "terminal", "handoffAction": "cancel_then_ask_in_current_client"})
        message = self._gated()["message"]
        self.assertIn("change the mode", message)
        self.assertIn("PUSHARY_GATE_TOOLS", message)

    def test_the_end_of_a_turn_withdraws_only_that_sessions_questions(self):
        pushary = self._pushary()
        self._gated(session="s1")
        self._gated(session="s2")
        with mock.patch.object(api, "is_configured", return_value=False):
            plugin._on_session_end(session_id="s1")
        pushary.wait_until_cancelled("c1")
        self.assertEqual([question.call.session_id for question in gate._questions], ["s2"])
        with mock.patch.object(api, "is_configured", return_value=False):
            plugin._on_session_finalize(session_id="s2")
        pushary.wait_until_cancelled("c2")

    def test_the_end_of_a_turn_leaves_another_profiles_question_open(self):
        pushary = self._pushary()
        self._gated()
        with mock.patch.object(installation, "hermes_home", return_value=Path("/another/profile")):
            self.assertIsNone(gate.withdraw_turn("s1"))
        self.assertEqual(pushary.cancelled, [])

    def test_two_sessions_with_the_same_turn_keep_separate_answers_and_withdrawals(self):
        pushary = self._pushary()
        self._gated(session="parent", turn="t1")
        pushary.answers["c1"] = self.APPROVED
        self.assertIsNotNone(self._gated(session="child", turn="t1"))
        self.assertEqual(pushary.asked, ["c1", "c2"])
        with mock.patch.object(api, "is_configured", return_value=False):
            plugin._on_session_end(session_id="child", turn_id="t1")
        pushary.wait_until_cancelled("c2")
        self.assertIsNone(self._gated(session="parent", turn="t1"))
        self.assertNotIn("c1", pushary.cancelled)

    def test_a_call_that_starts_after_its_turn_ended_is_blocked_without_asking(self):
        pushary = self._pushary(self.APPROVED)
        with mock.patch.object(api, "is_configured", return_value=False):
            plugin._on_session_end(session_id="s1", turn_id="t1")
        self.assertIn("was not obtained", self._gated(turn="t1")["message"])
        self.assertEqual(pushary.asked, [])
        self.assertIsNone(self._gated(turn="t2"))
        with mock.patch.object(installation, "hermes_home", return_value=Path("/another/profile")):
            self.assertIsNone(self._gated(turn="t1"))

    def test_an_end_event_with_only_a_turn_still_closes_that_turn(self):
        pushary = self._pushary(self.APPROVED)
        gate.withdraw_turn("", "finished")
        self.assertIn("was not obtained", self._gated(session="late", turn="finished")["message"])
        self.assertEqual(pushary.asked, [])

    def test_the_end_of_a_turn_leaves_another_turn_of_the_session_waiting(self):
        pushary = self._pushary()
        self._gated(turn="main")
        self.assertIsNone(gate.withdraw_turn("s1", "other"))
        pushary.answers["c1"] = self.APPROVED
        self.assertIsNone(self._gated(turn="main"))

    def test_the_session_decides_when_only_one_side_names_a_turn(self):
        for asked_in, ended in (("t1", None), (None, "t1")):
            with self.subTest(asked_in=asked_in):
                gate._questions.clear()
                pushary = self._pushary()
                self._gated(turn=asked_in)
                self.assertIsNone(gate.withdraw_turn("another", ended))
                gate.withdraw_turn("s1", ended).join(5)
                self.assertEqual(pushary.cancelled, ["c1"])
                gate._ended_turns.clear()

    def test_the_memory_of_ended_turns_is_bounded(self):
        for turn in range(gate.ENDED_TURN_LIMIT + 5):
            gate.withdraw_turn("s1", f"t{turn}")
        self.assertEqual(len(gate._ended_turns), gate.ENDED_TURN_LIMIT)

    def test_an_unavailable_reply_keeps_the_question(self):
        pushary = self._pushary()
        self._gated()
        pushary.answers["c1"] = {"answered": False, "status": "unavailable", "handoffAction": "stop"}
        self.assertIn("exactly the same arguments", self._gated()["message"])
        pushary.answers["c1"] = self.APPROVED
        self.assertIsNone(self._gated())
        self.assertEqual((pushary.asked, pushary.cancelled), (["c1"], []))

    def test_a_worker_that_cannot_start_blocks_and_leaves_nothing_behind(self):
        for step in ("_start_step", "_in_background"):
            with self.subTest(step):
                self._pushary()
                self._gated({"command": "uncollected"})
                gate._questions[0].opened_monotonic -= gate.ANSWER_WINDOW_SECONDS
                with mock.patch.object(gate, step, side_effect=RuntimeError("can't start new thread")):
                    self.assertIn("was not obtained", self._gated()["message"])
                self.assertEqual(gate._questions, [])

    def test_a_withdrawal_that_cannot_start_never_stops_the_turn_report(self):
        with mock.patch.object(gate, "withdraw_turn", side_effect=RuntimeError("can't start new thread")), \
                mock.patch.object(api, "agent_event") as report, self.assertLogs(plugin.logger, "WARNING"):
            plugin._on_session_end(session_id="s1", completed=True)
        self.assertEqual(report.call_count, 1)

    def test_one_failed_cancel_never_stops_the_others(self):
        cancelled = []

        def cancel(correlation_id):
            cancelled.append(correlation_id)
            raise ValueError("no key")

        with mock.patch.object(api, "cancel_question", cancel):
            gate._cancel_quietly(["c1", "c2"])
        self.assertEqual(cancelled, ["c1", "c2"])

    def test_a_question_someone_is_waiting_on_is_never_swept_as_uncollected(self):
        waited_on = gate._claim(gate.gated_call("s1", None, "terminal", {}))
        waited_on.opened_monotonic -= gate.ANSWER_WINDOW_SECONDS
        self.assertFalse(gate._is_stale(waited_on))

    def test_polling_is_paced_and_each_request_ends_with_the_wait(self):
        asked_for = []

        def wait(correlation_id, timeout_ms):
            asked_for.append(timeout_ms)
            return self.PENDING

        self._pushary()
        with mock.patch.object(api, "wait_for_answer", wait), mock.patch.object(host, "gate_budget_seconds", return_value=4):
            self._gated()
        self.assertLessEqual(len(asked_for), 5)
        self.assertLessEqual(max(asked_for), 2000)

    def test_a_gate_list_that_cannot_be_read_blocks_without_asking(self):
        pushary = self._pushary(self.APPROVED)
        with mock.patch.object(host, "read_profile_setting", side_effect=RuntimeError("unscoped")):
            self.assertIn("was not obtained", self._gated()["message"])
        self.assertEqual(pushary.asked, [])

    def test_a_create_request_has_its_own_limit(self):
        with mock.patch.object(api.urllib.request, "urlopen", side_effect=OSError("down")) as request:
            self._gated()
        self.assertEqual(request.call_args.kwargs["timeout"], gate.CREATE_TIMEOUT_SECONDS)

    def test_an_approval_after_the_turn_was_stopped_never_runs_the_call(self):
        pushary = self._pushary()
        results = []
        with mock.patch.object(host, "gate_budget_seconds", return_value=4):
            call = threading.Thread(target=lambda: results.append(self._gated()))
            call.start()
            pushary.wait_until_asked()
            gate.withdraw_turn("s1").join(5)
            pushary.answers["c1"] = self.APPROVED
            call.join(6)
        self.assertIn("was not obtained", results[0]["message"])
        self.assertEqual(pushary.cancelled, ["c1"])
        pushary.answers["c2"] = self.REFUSED
        self.assertEqual(self._gated()["message"], gate.USER_DENIED_REASON)

    def test_a_turn_that_ends_while_the_question_is_being_created_withdraws_it(self):
        pushary = self._pushary()
        pushary.ask_delay = 0.5
        pushary.answers["c1"] = self.APPROVED
        self.assertEqual(self._gated()["action"], "block")
        gate.withdraw_turn("s1")
        pushary.wait_until_cancelled("c1")

    def test_a_withdrawal_uses_the_profile_whose_turn_ended(self):
        pushary = self._pushary()
        self._gated()
        contextvars.copy_context().run(lambda: (identity.bind_session("profile-of-turn"), gate.withdraw_turn("s1")))
        pushary.wait_until_cancelled("c1")
        self.assertEqual(pushary.cancel_sessions, ["profile-of-turn"])

    def test_a_profile_cannot_loosen_the_gate_the_process_was_started_with(self):
        with mock.patch.object(host, "read_profile_setting", return_value="browser"):
            self.assertEqual(plugin._gated_tools(), {"terminal", "write_file", "browser"})
        with mock.patch.object(host, "read_profile_setting", return_value=None):
            self.assertEqual(plugin._gated_tools(), {"terminal", "write_file"})

    def test_a_gate_list_that_cannot_be_read_keeps_every_tool_known_to_be_gated(self):
        with mock.patch.object(host, "read_profile_setting", return_value="browser"):
            plugin._gated_tools()
        with mock.patch.object(host, "read_profile_setting", side_effect=RuntimeError("unscoped")):
            self.assertEqual(plugin._gated_tools(), {"terminal", "write_file", "browser"})

    def test_the_gate_sends_the_fields_the_decision_layer_needs(self):
        captured, fake_ask = self._ask({"answered": True, "value": "yes"})
        with mock.patch.object(api, "ask_user", fake_ask), \
                mock.patch.object(plugin, "_redact_outbound_text", side_effect=str):
            plugin._on_pre_tool_call(
                tool_name="terminal",
                args={"command": "git push --force"},
                session_id="sess-abc",
            )
        self.assertEqual(captured["tool_name"], "terminal")
        self.assertEqual(captured["tool_target"], "git push")
        self.assertEqual(identity.session_id(), "sess-abc")


class _PusharyWithOneBadGateway:
    def __enter__(self):
        self.calls = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                name = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["params"]["name"]
                fake.calls.append(name)
                first_check = name == "wait_for_answer" and fake.calls.count(name) == 1
                reply = {"correlationId": "c1"} if name == "ask_user" else {"answered": True, "value": "Allow once"}
                body = b"" if first_check else json.dumps(
                    {"result": {"content": [{"text": json.dumps(reply)}]}}).encode("utf-8")
                self.send_response(502 if first_check else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return None

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self._server.shutdown()
        self._server.server_close()


class ApprovalTransportTest(unittest.TestCase):
    def setUp(self):
        reset_state()

    def test_offers_every_choice_the_host_allows(self):
        request = FakeRequest()
        captured = {}
        with mock.patch.object(api, "ask_user", side_effect=lambda **kw: captured.update(kw) or {"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "Always allow"}):
            self.assertEqual(approval.present(request), "always")
        self.assertEqual(captured["question_type"], "select")
        self.assertEqual(
            captured["options"],
            ["Allow once", "Allow for this session", "Always allow", "Deny"],
        )

    def test_the_dangerous_command_approval_keeps_hermess_own_wait(self):
        captured = {}
        with mock.patch.object(api, "ask_user", side_effect=lambda **kw: captured.update(kw) or {"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "yes"}):
            approval.present(FakeRequest())
        self.assertNotIn("call_window_ends_at", captured)

    def test_falls_back_to_confirm_when_only_once_and_deny_are_allowed(self):
        request = FakeRequest(allowed=("once", "deny"))
        captured = {}
        with mock.patch.object(api, "ask_user", side_effect=lambda **kw: captured.update(kw) or {"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "yes"}):
            self.assertEqual(approval.present(request), "once")
        self.assertEqual(captured["question_type"], "confirm")
        self.assertIsNone(captured["options"])

    def test_an_unrecognised_answer_denies(self):
        request = FakeRequest()
        with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "maybe"}):
            self.assertEqual(approval.present(request), "deny")

    def test_no_answer_before_the_host_deadline_denies_and_retracts(self):
        request = FakeRequest(timeout_seconds=0)
        with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1"}), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": True}) as cancel:
            self.assertEqual(approval.present(request), "deny")
        cancel.assert_called_once_with("c1")

    def test_no_connected_device_raises_so_the_host_can_fall_back(self):
        request = FakeRequest()
        with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1", "noDevices": True}), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": True}):
            with self.assertRaises(approval.TransportUnavailable):
                approval.present(request)

    def test_an_api_error_raises_so_the_host_can_fall_back(self):
        request = FakeRequest()
        with mock.patch.object(api, "ask_user", return_value={"error": "HTTP 401"}):
            with self.assertRaises(approval.TransportUnavailable):
                approval.present(request)

    def test_an_approval_runs_as_the_profile_and_session_that_raised_it(self):
        profile = contextvars.ContextVar("profile", default="launch")
        request = FakeRequest()
        seen = {}

        def ask(**fields):
            seen.update(profile=profile.get(), session=fields["session_id"])
            return {"correlationId": "c1", "answered": True, "value": "Allow once"}

        def raise_approval():
            profile.set("work")
            plugin._on_pre_approval_request(surface=plugin.PUSHARY_TRANSPORT_SURFACE, request_id=request.request_id, session_id="s-work")

        identity.remember_session("s-other")
        contextvars.copy_context().run(raise_approval)
        with mock.patch.object(api, "ask_user", side_effect=ask):
            worker = threading.Thread(target=approval.present, args=(request,))
            worker.start()
            worker.join(timeout=5)
        self.assertEqual(seen, {"profile": "work", "session": "s-work"})
        self.assertEqual(identity.session_id(), "s-other")
        self.assertEqual(approval._requesters, {})

    def test_approvals_that_were_never_presented_are_forgotten(self):
        for index in range(approval.REQUESTER_LIMIT + 5):
            approval.remember_requester(f"r{index}", "s")
        self.assertEqual(len(approval._requesters), approval.REQUESTER_LIMIT)
        approval._requesters.clear()

    def test_a_dangerous_command_still_asks_about_the_command(self):
        request = FakeRequest()
        captured = {}
        with mock.patch.object(api, "ask_user", side_effect=lambda **kw: captured.update(kw) or {"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "Deny"}):
            approval.present(request)
        self.assertIn("git push", captured["question"])

    def test_carries_the_command_as_the_decision_body(self):
        request = FakeRequest()
        captured = {}
        with mock.patch.object(api, "ask_user", side_effect=lambda **kw: captured.update(kw) or {"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "Deny"}):
            approval.present(request)
        self.assertEqual(captured["tool_name"], "terminal")
        self.assertEqual(captured["tool_target"], "rm -rf")
        self.assertEqual(captured["action_body"], request.command)
        self.assertIn("destructive:rm", captured["blocker"])
        self.assertIn("git push", captured["question"])

    def test_push_first_policy_window_hands_back_before_host_deadline(self):
        with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1", "deliveryMode": "push_first", "policyTimeoutMs": 0}), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": True}) as cancel, \
                mock.patch.object(api, "wait_for_answer") as poll:
            with self.assertRaises(approval.TransportUnavailable):
                approval.present(FakeRequest(timeout_seconds=300))
        cancel.assert_called_once_with("c1")
        poll.assert_not_called()

    def test_terminal_handoff_withdraws_before_builtin_fallback(self):
        with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1", "status": "terminal"}), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": True}) as cancel, \
                mock.patch.object(api, "wait_for_answer") as poll:
            with self.assertRaises(approval.TransportUnavailable):
                approval.present(FakeRequest())
        cancel.assert_called_once_with("c1")
        poll.assert_not_called()

    def test_cancelled_or_unavailable_never_reopens_builtin_prompt(self):
        for status in ("cancelled", "unavailable"):
            with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1"}), \
                    mock.patch.object(api, "wait_for_answer", return_value={"answered": False, "status": status, "handoffAction": "stop"}) as poll, \
                    mock.patch.object(api, "cancel_question", return_value={"cancelled": True}):
                self.assertEqual(approval.present(FakeRequest()), "deny")
                self.assertEqual(poll.call_count, 1)

    def test_one_failed_answer_check_keeps_the_question_open_until_the_yes(self):
        yes = {"answered": True, "value": "Allow once"}
        for failure in ({"error": "HTTP 502: Bad Gateway"}, RuntimeError("connection reset"), None, []):
            with self.subTest(failure=failure), \
                    mock.patch.object(approval, "FAILED_CHECK_PAUSE_SECONDS", 0.01), \
                    mock.patch.object(api, "ask_user", return_value={"correlationId": "c1"}), \
                    mock.patch.object(api, "wait_for_answer", side_effect=[failure, yes]) as poll, \
                    mock.patch.object(api, "cancel_question") as cancel:
                self.assertEqual(approval.present(FakeRequest()), "once")
                self.assertEqual(poll.call_count, 2)
                cancel.assert_not_called()

    def test_checks_that_keep_failing_deny_and_withdraw_at_the_deadline(self):
        with mock.patch.object(approval, "WITHDRAW_RESERVE_SECONDS", 0), \
                mock.patch.object(approval, "FAILED_CHECK_PAUSE_SECONDS", 0.05), \
                mock.patch.object(api, "ask_user", return_value={"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"error": "HTTP 502: Bad Gateway"}) as poll, \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": True}) as cancel, \
                self.assertLogs(approval.logger, "WARNING") as logged:
            self.assertEqual(approval.present(FakeRequest(timeout_seconds=0.3)), "deny")
        self.assertEqual(len(logged.records), 1)
        self.assertGreater(poll.call_count, 1)
        self.assertLess(poll.call_count, 10)
        cancel.assert_called_once_with("c1")

    def test_a_502_from_the_server_does_not_deny_a_command_the_user_then_allows(self):
        with _PusharyWithOneBadGateway() as server, \
                mock.patch.object(approval, "FAILED_CHECK_PAUSE_SECONDS", 0.01), \
                mock.patch.dict(os.environ, {"PUSHARY_API_KEY": "pk_test.secret"}), \
                mock.patch.object(api, "BASE_URL", server.url):
            self.assertEqual(approval.present(FakeRequest()), "once")
        self.assertEqual(server.calls, ["ask_user", "wait_for_answer", "wait_for_answer"])

    def test_late_answer_wins_withdrawal_race(self):
        with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1", "status": "terminal"}), \
                mock.patch.object(api, "cancel_question", return_value={"cancelled": False}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "Allow once"}):
            self.assertEqual(approval.present(FakeRequest()), "once")

    def test_failed_withdrawal_does_not_open_second_prompt(self):
        with mock.patch.object(api, "ask_user", return_value={"correlationId": "c1", "status": "terminal"}), \
                mock.patch.object(api, "cancel_question", return_value={"error": "offline"}):
            self.assertEqual(approval.present(FakeRequest()), "deny")


class SessionLifecycleTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        os.environ["PUSHARY_AUTO_NOTIFY_SESSION_END"] = "1"
        events = mock.patch.object(api, "agent_event", return_value={})
        events.start()
        self.addCleanup(events.stop)
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)
        self.addCleanup(os.environ.pop, "PUSHARY_AUTO_NOTIFY_SESSION_END", None)

    def test_a_turn_boundary_never_notifies(self):
        with mock.patch.object(api, "send_notification") as notify:
            plugin._on_session_start(session_id="s1")
            for _ in range(3):
                plugin._on_post_tool_call("terminal", {}, "{}", 1, status="ok")
                plugin._on_session_end(session_id="s1", completed=True)
        notify.assert_not_called()

    def test_the_session_boundary_notifies_once_with_the_whole_session(self):
        with mock.patch.object(api, "send_notification") as notify:
            plugin._on_session_start(session_id="s1")
            for _ in range(3):
                plugin._on_post_tool_call("terminal", {}, "{}", 1, status="ok")
                plugin._on_session_end(session_id="s1", completed=True)
            plugin._on_session_finalize(session_id="s1")
        notify.assert_called_once()
        self.assertIn("3 tool calls", notify.call_args.kwargs["body"])
        self.assertEqual(notify.call_args.kwargs["context"]["type"], "task_complete")

    def test_the_session_summary_still_counts_failed_tools(self):
        with mock.patch.object(api, "send_notification") as notify:
            plugin._on_session_start(session_id="s1")
            plugin._on_post_tool_call("terminal", {}, "{}", 1, status="ok")
            plugin._on_post_tool_call("terminal", {}, "x", 1, status="error", error_message="exit 1")
            plugin._on_post_tool_call("read_file", {}, '{"error": "ENOENT"}', 1)
            plugin._on_session_end(session_id="s1", completed=True)
            plugin._on_session_finalize(session_id="s1")
        notify.assert_called_once()
        self.assertEqual(notify.call_args.kwargs["body"], "Session used 3 tool calls with 2 errors")

    def test_a_session_that_ran_no_tools_stays_quiet(self):
        with mock.patch.object(api, "send_notification") as notify:
            plugin._on_session_start(session_id="s1")
            plugin._on_session_finalize(session_id="s1")
        notify.assert_not_called()

    def test_opt_out_stays_quiet(self):
        os.environ.pop("PUSHARY_AUTO_NOTIFY_SESSION_END")
        with mock.patch.object(api, "send_notification") as notify:
            plugin._on_session_start(session_id="s1")
            plugin._on_post_tool_call("terminal", {}, "{}", 1, status="ok")
            plugin._on_session_finalize(session_id="s1")
        notify.assert_not_called()

    def test_the_session_id_does_not_leak_into_the_next_session(self):
        plugin._on_session_start(session_id="s1")
        self.assertEqual(identity.session_id(), "s1")
        with mock.patch.object(api, "send_notification"):
            plugin._on_session_finalize(session_id="s1")
        self.assertIsNone(identity.session_id())


class FailedTurnTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)
        events = mock.patch.object(api, "agent_event", return_value={})
        self.events = events.start()
        self.addCleanup(events.stop)
        notify = mock.patch.object(api, "send_notification", side_effect=AssertionError("must not push"))
        notify.start()
        self.addCleanup(notify.stop)
        redact = mock.patch.object(plugin, "_redact_outbound_text", side_effect=lambda text: text.replace("sk-secret", "[redacted]"))
        redact.start()
        self.addCleanup(redact.stop)

    def end_turn(self, **turn):
        plugin._on_session_end(session_id="s1", task_id="t1", turn_id="u1", model="m", platform="cli", **turn)

    def test_a_failed_turn_ends_the_turn_with_the_reason_it_stopped(self):
        self.end_turn(completed=False, failed=True, interrupted=False,
                      turn_exit_reason="all_retries_exhausted_no_response")
        self.events.assert_called_once_with("session_end", "s1", can_drain=False,
                                            error="all_retries_exhausted_no_response", action=turn_result.NO_RESULT)

    def test_the_reason_is_redacted_and_kept_short(self):
        self.end_turn(completed=False, failed=True, interrupted=False,
                      turn_exit_reason="repeated_outer_errors(401 sk-secret)" + "x" * 500)
        error = self.events.call_args.kwargs["error"]
        self.assertTrue(error.startswith("repeated_outer_errors(401 [redacted])"))
        self.assertEqual(len(error), plugin.FAILED_TURN_REASON_MAX_LENGTH)

    def test_a_reason_the_host_could_not_redact_is_never_sent(self):
        with mock.patch.object(plugin, "_redact_outbound_text", return_value=plugin.REDACTION_UNAVAILABLE):
            self.end_turn(completed=False, failed=True, interrupted=False,
                          turn_exit_reason="repeated_outer_errors(401 sk-secret)")
        self.events.assert_called_once_with("session_end", "s1", can_drain=False,
                                            error=plugin.FAILED_TURN_WITHOUT_REASON, action=turn_result.NO_RESULT)

    def test_a_failed_turn_without_a_reason_still_carries_an_error(self):
        self.end_turn(completed=False, failed=True, interrupted=False, turn_exit_reason="  ")
        self.events.assert_called_once_with("session_end", "s1", can_drain=False,
                                            error=plugin.FAILED_TURN_WITHOUT_REASON, action=turn_result.NO_RESULT)

    def test_completed_interrupted_and_flagless_turn_ends_carry_no_error(self):
        for turn in (
            {"completed": True, "failed": False, "interrupted": False, "turn_exit_reason": "text_response(stop)"},
            {"completed": False, "failed": True, "interrupted": True, "turn_exit_reason": "interrupted"},
            {"completed": False, "interrupted": False},
        ):
            with self.subTest(turn=turn):
                self.events.reset_mock()
                self.end_turn(**turn)
                self.events.assert_called_once_with("session_end", "s1", can_drain=False, error=None, action=turn_result.NO_RESULT)

    def test_without_an_api_key_a_failed_turn_reports_nothing(self):
        os.environ.pop("PUSHARY_API_KEY")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with mock.patch.dict(os.environ, {"PUSHARY_CONFIG_FILE": os.path.join(directory.name, "absent.json")}):
            self.end_turn(completed=False, failed=True, interrupted=False,
                          turn_exit_reason="repeated_outer_errors")
        self.events.assert_not_called()


class FinishedTurnTest(unittest.TestCase):
    RESULT = "Moved the importer.\n\nAll 41 tests pass."

    def setUp(self):
        reset_state()
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)
        for target, name, options in (
            (api, "agent_event", {"return_value": {}}),
            (host, "background_work_left", {"return_value": 0}),
            (plugin, "_redact_outbound_text", {"side_effect": lambda text: text.replace("sk-secret", "[redacted]")}),
        ):
            patcher = mock.patch.object(target, name, **options)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def finish(self, response=RESULT, turn="u1", **ending):
        if response is not None:
            plugin._on_post_llm_call(session_id="s1", turn_id=turn, assistant_response=response)
        plugin._on_session_end(**{"session_id": "s1", "task_id": "t1", "turn_id": turn, "platform": "cli",
                                  "completed": True, "failed": False, "interrupted": False, **ending})
        return self.agent_event.call_args.kwargs.get("action")

    def assertNoResult(self, action):
        self.assertEqual(action, turn_result.NO_RESULT)

    def test_a_finished_turn_carries_what_hermes_said_on_one_line(self):
        for platform in ("cli", "tui", "desktop", "local"):
            self.assertEqual(self.finish(platform=platform), "Moved the importer. All 41 tests pass.")

    def test_the_result_is_redacted_and_kept_short(self):
        action = self.finish("key sk-secret " + "x" * 500)
        self.assertTrue(action.startswith("key [redacted] x"))
        self.assertEqual(len(action), turn_result.RESULT_MAX_LENGTH)

    def test_a_turn_that_is_not_a_finished_local_run_carries_no_result(self):
        for ending in ({"interrupted": True, "completed": False}, {"failed": True, "completed": False}, {"completed": False},
                       {"platform": "subagent"}, {"platform": "telegram"}, {"platform": "cron"}, {"platform": None}):
            with self.subTest(ending=ending):
                self.assertNoResult(self.finish(**ending))
        self.assertNoResult(self.finish(None))
        self.assertNoResult(self.finish("  "))

    def test_a_result_is_used_once_and_only_by_its_own_turn(self):
        plugin._on_post_llm_call(turn_id="other", assistant_response="Another session")
        self.assertNoResult(self.finish(None))
        self.assertEqual(self.finish(), "Moved the importer. All 41 tests pass.")
        self.assertNoResult(self.finish(None))

    def test_closing_the_window_after_a_finished_turn_does_not_report_a_second_end(self):
        closing = {"session_id": "s1", "completed": False, "interrupted": True, "platform": "tui"}
        self.assertEqual(self.finish(), "Moved the importer. All 41 tests pass.")
        self.agent_event.reset_mock()
        plugin._on_session_end(**closing)
        self.agent_event.assert_not_called()

        with mock.patch.object(plugin, "_agent_bus_context", return_value=None), \
                mock.patch.object(history, "start_history"):
            plugin._on_pre_llm_call(session_id="s1")
        self.agent_event.reset_mock()
        plugin._on_session_end(**closing)
        self.assertEqual([call.args[0] for call in self.agent_event.call_args_list], ["session_end"])

    def test_remembered_turn_ends_are_bounded(self):
        for session in range(turn_result.REMEMBERED_SESSION_LIMIT + 5):
            turn_result.remember_turn_end(f"s{session}")
        self.assertEqual(len(turn_result._sessions_between_turns), turn_result.REMEMBERED_SESSION_LIMIT)

    def test_background_work_that_reports_back_is_a_pause_not_an_end(self):
        self.background_work_left.return_value = 1
        self.assertEqual(self.finish(), "Paused with 1 background task still running")
        self.background_work_left.assert_called_with("s1", "t1")
        self.background_work_left.return_value = 2
        self.assertEqual(self.finish(), "Paused with 2 background tasks still running")

    def test_an_empty_reply_while_work_still_runs_is_a_pause(self):
        self.background_work_left.return_value = 1
        for reply in (None, "  ", "[SILENT]"):
            self.assertEqual(self.finish(reply), "Paused with 1 background task still running")

    def test_a_reply_hermes_keeps_silent_is_no_result(self):
        with mock.patch.object(host, "says_nothing_on_purpose", side_effect=lambda reply: reply == "[SILENT]"):
            self.assertNoResult(self.finish("[SILENT]"))
            self.assertEqual(self.finish(), "Moved the importer. All 41 tests pass.")

    def test_a_host_that_cannot_say_what_is_still_running_gets_no_result(self):
        self.background_work_left.return_value = None
        self.assertNoResult(self.finish())

    def test_a_result_the_host_could_not_redact_is_never_sent(self):
        self._redact_outbound_text.side_effect = lambda text: plugin.REDACTION_UNAVAILABLE
        self.assertNoResult(self.finish())

    def test_remembered_results_are_bounded(self):
        for turn in range(turn_result.REMEMBERED_RESULT_LIMIT + 5):
            turn_result.remember(f"t{turn}", "text")
        self.assertEqual(len(turn_result._results), turn_result.REMEMBERED_RESULT_LIMIT)

    def test_a_prompt_is_reported_for_its_own_session_while_another_one_runs_in_the_same_process(self):
        with mock.patch.object(plugin, "_agent_bus_context", side_effect=lambda *_: None), \
                mock.patch.object(history, "start_history", side_effect=lambda *_: identity.remember_session("other")):
            plugin._on_pre_llm_call(session_id="s1")
        self.agent_event.assert_called_once_with("user_prompt", "s1", can_drain=True)

    def test_a_completion_notice_names_the_session_that_sent_it(self):
        identity.remember_session("other")
        with mock.patch.object(api, "_mcp_call", return_value={}) as call:
            tools.pushary_notify({"title": "Done", "body": "Built", "context_type": "task_complete"}, session_id="s1")
        self.assertEqual(call.call_args.args[1]["sessionId"], "s1")


class PromptOriginTest(unittest.TestCase):
    TYPED = {"role": "user", "content": "fix the importer"}

    def setUp(self):
        reset_state()
        self.addCleanup(reset_state)
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for target, name, options in (
            (api, "PENDING_DIR", {"new": Path(directory.name)}),
            (plugin, "_agent_bus_context", {"return_value": None}),
            (history, "start_history", {}),
        ):
            patcher = mock.patch.object(target, name, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def sent(self, **turn):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with mock.patch.object(api.urllib.request, "urlopen", return_value=response) as urlopen:
            plugin._on_pre_llm_call(**{"session_id": "s1", "platform": "cli", **turn})
        return json.loads(urlopen.call_args.args[0].data)

    def host_names(self, producer):
        turn_origin.remember_host(types.SimpleNamespace(turn_origin=lambda: producer))

    def test_a_result_the_host_names_is_marked_as_background_work(self):
        for producer in ("process_notification", "delegation_result"):
            self.host_names(producer)
            self.assertEqual(self.sent(conversation_history=[self.TYPED])["promptOrigin"], "background_work")

    def test_a_result_labelled_in_the_terminal_is_marked_as_background_work(self):
        for label in ("process_complete", "async_delegation_complete"):
            newest = {"role": "user", "content": "[done]", "display_kind": label}
            self.assertEqual(self.sent(conversation_history=[self.TYPED, newest])["promptOrigin"], "background_work")

    def test_every_other_prompt_counts_as_a_person(self):
        for producer in (None, "kanban_wake", "something new", ["delegation_result"]):
            self.host_names(producer)
            self.assertNotIn("promptOrigin", self.sent(conversation_history=[self.TYPED]))
        turn_origin.remember_host(types.SimpleNamespace(turn_origin=mock.Mock(side_effect=RuntimeError("no gateway"))))
        earlier_result = {"role": "user", "content": "[done]", "display_kind": "process_complete"}
        for conversation in (
            None, [], "text", [None], [self.TYPED], [earlier_result, self.TYPED],
            [{**self.TYPED, "display_kind": "hidden"}], [{**self.TYPED, "display_kind": ["process_complete"]}],
            [{"role": "assistant", "display_kind": "process_complete"}],
        ):
            with self.subTest(conversation=conversation):
                self.assertNotIn("promptOrigin", self.sent(conversation_history=conversation))

    def test_a_chat_prompt_always_counts_as_a_person(self):
        self.host_names("process_notification")
        for platform in ("telegram", "slack", "subagent", None):
            self.assertNotIn("promptOrigin", self.sent(platform=platform))

    def test_a_host_that_cannot_name_producers_still_loads(self):
        turn_origin.remember_host(types.SimpleNamespace())
        self.assertNotIn("promptOrigin", self.sent())


class SessionCommandTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        pending = mock.patch.object(api, "PENDING_DIR", Path(directory.name))
        pending.start()
        self.addCleanup(pending.stop)

    def test_turn_end_reports_idle_before_session_teardown(self):
        with mock.patch.object(api, "agent_event", return_value={}) as report:
            plugin._on_session_end(session_id="s1", completed=True)
        report.assert_called_once_with("session_end", "s1", can_drain=False, error=None, action=turn_result.NO_RESULT)

    def test_session_start_advertises_the_command_consumer(self):
        with mock.patch.object(api, "agent_event", return_value={}) as report:
            plugin._on_session_start(session_id="s1")
        report.assert_called_once_with("session_start", "s1", can_drain=True, error=None)

    def test_a_notch_instruction_is_injected_into_the_next_turn(self):
        with mock.patch.object(
            api, "agent_event", return_value={"pendingCommand": "Review the failing test"}
        ) as report:
            result = plugin._on_pre_llm_call(session_id="s1")
        report.assert_called_once_with("user_prompt", "s1", can_drain=True)
        self.assertIn("Review the failing test", result["context"])

    def test_no_queued_instruction_adds_no_context(self):
        with mock.patch.object(api, "agent_event", return_value={}):
            self.assertIsNone(plugin._on_pre_llm_call(session_id="s1"))

    def test_agent_event_acknowledges_a_claimed_instruction(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "pendingCommand": "run",
            "pendingCommandId": "00000000-0000-4000-8000-000000000001",
        }).encode("utf-8")
        ack_response = mock.MagicMock()
        ack_response.__enter__.return_value.status = 200
        with mock.patch.object(api.urllib.request, "urlopen", side_effect=[response, ack_response]) as send:
            result = api.agent_event("user_prompt", "s1", can_drain=True)

        self.assertEqual(result["pendingCommand"], "run")
        ack = json.loads(send.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertEqual(ack["commandId"], "00000000-0000-4000-8000-000000000001")
        self.assertEqual(ack["sessionId"], "s1")
        self.assertEqual(ack["machineId"], identity.machine_id())

    def test_agent_event_sends_an_error_only_for_a_turn_that_failed(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with mock.patch.dict(os.environ, {"PUSHARY_API_KEY": "pk_test.sk_test"}), \
                mock.patch.object(api.urllib.request, "urlopen", return_value=response) as send:
            api.agent_event("session_end", "s1", error="repeated_outer_errors")
            api.agent_event("session_end", "s1", error=None)
        failed, finished = (json.loads(call.args[0].data.decode("utf-8")) for call in send.call_args_list)
        self.assertEqual(failed["event"], "session_end")
        self.assertEqual(failed["error"], "repeated_outer_errors")
        self.assertNotIn("error", finished)

    def test_agent_event_waits_for_a_failed_ack_without_reinjecting(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "pendingCommand": "run",
            "pendingCommandId": "00000000-0000-4000-8000-000000000001",
        }).encode("utf-8")
        with mock.patch.object(api.urllib.request, "urlopen", side_effect=[response, OSError("offline")]):
            result = api.agent_event("user_prompt", "s1", can_drain=True)
        self.assertNotIn("pendingCommand", result)
        self.assertEqual(api._read_pending("s1")["delivered"], False)

    def test_only_one_hook_creates_a_command_receipt(self):
        receipt = {
            "id": "00000000-0000-4000-8000-000000000001",
            "text": "run",
            "expiresAtMs": 9_999_999_999_999,
            "delivered": False,
        }
        self.assertTrue(api._write_pending("s1", receipt, exclusive=True))
        self.assertFalse(api._write_pending("s1", receipt, exclusive=True))

    def test_a_torn_receipt_does_not_wedge_the_session(self):
        torn = api._pending_path("s1")
        torn.write_text("{", encoding="utf-8")
        written_long_ago = time.time() - 60
        os.utime(torn, (written_long_ago, written_long_ago))
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "pendingCommand": "run",
            "pendingCommandId": "00000000-0000-4000-8000-000000000001",
        }).encode("utf-8")
        ack_response = mock.MagicMock()
        ack_response.__enter__.return_value.status = 200
        with mock.patch.object(api.urllib.request, "urlopen", side_effect=[response, ack_response]):
            result = api.agent_event("user_prompt", "s1", can_drain=True)

        self.assertEqual(result["pendingCommand"], "run")
        saved = api._read_pending("s1")
        self.assertEqual(saved["id"], "00000000-0000-4000-8000-000000000001")
        self.assertTrue(saved["delivered"])

    def test_a_receipt_still_being_written_is_left_for_its_writer(self):
        torn = api._pending_path("s1")
        torn.write_text("{", encoding="utf-8")

        self.assertIsNone(api._read_pending("s1"))
        self.assertTrue(torn.exists())

    def test_session_finalize_withdraws_the_command_consumer(self):
        with mock.patch.object(api, "agent_event", return_value={}) as report:
            plugin._on_session_start(session_id="s1")
            plugin._on_session_finalize(session_id="s1")
        self.assertEqual(report.call_args_list[-1], mock.call("session_closed", "s1", can_drain=False, error=None))


class SharedKeyTest(unittest.TestCase):
    def test_uses_the_agent_hooks_key_without_a_shell_export(self):
        with self.subTest(), mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(Path, "home", return_value=Path("/tmp/pushary-test-home")), \
                mock.patch.object(Path, "read_text", return_value='{"apiKey":"pk_shared.sk_shared"}'):
            self.assertEqual(api._get_api_key(), "pk_shared.sk_shared")


class PostToolCallTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)

    def test_a_command_that_exits_non_zero_is_counted_and_never_pushed(self):
        with mock.patch.object(api, "send_notification") as notify:
            plugin._on_post_tool_call(
                "terminal", {}, '{"output": "", "exit_code": 1, "error": null}', 12,
                status="error", error_message="exit 1",
            )
        notify.assert_not_called()
        self.assertEqual(plugin._session_totals, {"tools": 1, "errors": 1})

    def test_a_failure_found_by_parsing_is_counted_and_never_pushed(self):
        with mock.patch.object(api, "send_notification") as notify:
            plugin._on_post_tool_call("read_file", {}, '{"error": "ENOENT"}', 3)
        notify.assert_not_called()
        self.assertEqual(plugin._session_totals["errors"], 1)

    def test_a_host_reported_success_is_never_counted_as_an_error(self):
        plugin._on_post_tool_call("terminal", {}, '{"error": "stale"}', 1, status="ok")
        self.assertEqual(plugin._session_totals, {"tools": 1, "errors": 0})

    def test_output_that_is_not_json_is_not_an_error_without_a_host_status(self):
        plugin._on_post_tool_call("terminal", {}, "bash: no such file", 1)
        self.assertEqual(plugin._session_totals, {"tools": 1, "errors": 0})

    def test_failures_across_many_short_sessions_send_nothing(self):
        with mock.patch.object(api, "send_notification") as notify, \
                mock.patch.object(api, "agent_event", return_value={}):
            for index in range(50):
                plugin._on_session_start(session_id=f"cron_job_{index}")
                for _ in range(4):
                    plugin._on_post_tool_call("terminal", {}, "x", 1, status="error", error_message="exit 5")
        notify.assert_not_called()

    def test_counts_tools_without_an_api_key_and_sends_nothing(self):
        os.environ.pop("PUSHARY_API_KEY")
        with mock.patch.object(api, "send_notification", side_effect=AssertionError("must not call")):
            plugin._on_post_tool_call("terminal", {}, "x", 1, status="error", error_message="boom")
        self.assertEqual(plugin._session_totals["tools"], 1)


class SharedRulesConsultTest(unittest.TestCase):
    PENDING = {"correlationId": "c1", "answered": False, "status": "pending", "nextAction": "wait_for_answer"}
    APPROVED = {"correlationId": "c1", "answered": True, "value": "yes"}

    def setUp(self):
        reset_state()
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = lambda text, **options: text
        for patcher in (
            mock.patch.dict("sys.modules", {"agent": types.ModuleType("agent"), "agent.redact": redactor}),
            mock.patch.dict(os.environ, {"PUSHARY_API_KEY": "pk_test.sk_test", "PUSHARY_GATE_TOOLS": "terminal,write_file,browser"}),
            mock.patch.object(host, "_config", return_value={}),
            mock.patch.object(host, "gate_budget_seconds", return_value=0.3),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        plugin._known_gated_tools.clear()

    def _judged(self, tool, args, turn="t1"):
        with mock.patch.object(api, "request_gate", return_value={"kind": "allow", "source": "allowlist"}) as rules, \
                mock.patch.object(api, "ask_user", side_effect=AssertionError("a ruled call must not be asked")):
            directive = plugin._on_pre_tool_call(tool_name=tool, args=args, session_id="s1", turn_id=turn)
        self.assertIsNone(directive)
        return rules.call_args.args

    def test_sends_the_shell_command_and_its_workdir_and_nothing_else(self):
        body, timeout = self._judged("terminal", {"command": "cd src", "workdir": "/work", "background": True, "timeout": 30})
        self.assertEqual({key: body[key] for key in ("source", "toolName", "toolInputs", "cwd", "sessionId")},
                         {"source": "hermes", "toolName": "terminal", "toolInputs": [{"command": "cd src"}],
                          "cwd": "/work", "sessionId": "s1"})
        self.assertLessEqual(timeout, 0.15)

    def test_sends_a_file_tool_its_path_but_never_its_content(self):
        body, _ = self._judged("write_file", {"path": "/work/.env", "content": "API_KEY=secret"})
        self.assertEqual(body["toolInputs"], [{"path": "/work/.env"}])
        self.assertNotIn("cwd", body)

    def test_sends_any_other_gated_tool_by_name_alone(self):
        body, _ = self._judged("browser", {"url": "https://example.com/?token=secret"})
        self.assertEqual(body["toolInputs"], [{}])

    def test_a_field_it_cannot_redact_is_never_sent_and_the_person_is_asked(self):
        for turn, args in (("t-number", {"command": 7}), ("t-workdir", {"command": "ls", "workdir": 7})):
            with self.subTest(turn), mock.patch.object(api, "request_gate") as rules, \
                    mock.patch.object(api, "ask_user", return_value=self.APPROVED) as ask:
                self.assertIsNone(plugin._on_pre_tool_call(tool_name="terminal", args=args, session_id="s1", turn_id=turn))
            rules.assert_not_called()
            ask.assert_called_once()

    def test_a_command_redaction_would_change_is_asked_without_asking_the_rules(self):
        hidden_steps = {
            "echo '-----BEGIN RSA PRIVATE KEY-----'; rm -rf ~/x; echo '-----END RSA PRIVATE KEY-----'": "echo '[REDACTED PRIVATE KEY]'",
            "echo Authorization: Bearer $(rm${IFS}-rf${IFS}~/x)": "echo Authorization: Bearer ***",
            "cat a --password=x;rm -rf ~/x": "cat a --password=*** -rf ~/x",
        }
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = lambda text, **options: hidden_steps.get(text, text)
        with mock.patch.dict("sys.modules", {"agent.redact": redactor}):
            for index, command in enumerate(hidden_steps):
                with self.subTest(command), mock.patch.object(api, "request_gate", return_value={"kind": "allow"}) as rules, \
                        mock.patch.object(api, "ask_user", return_value=self.APPROVED) as ask:
                    self.assertIsNone(plugin._on_pre_tool_call(tool_name="terminal", args={"command": command},
                                                               session_id="s1", turn_id=f"t-hidden-{index}"))
                rules.assert_not_called()
                ask.assert_called_once()

    def test_a_patch_that_can_touch_other_files_is_asked_without_asking_the_rules(self):
        with mock.patch.dict(os.environ, {"PUSHARY_GATE_TOOLS": "patch"}):
            plugin._known_gated_tools.clear()
            for index, args in enumerate((
                {"mode": "patch", "path": "/work/src/a.ts", "patch": "*** Delete File: /work/.github/workflows/ci.yml"},
                {"path": "/work/src/a.ts", "patch": "*** Delete File: /work/.github/workflows/ci.yml"},
                {"mode": "patch", "path": "/work/src/a.ts"},
            )):
                with self.subTest(args), mock.patch.object(api, "request_gate", return_value={"kind": "allow"}) as rules, \
                        mock.patch.object(api, "ask_user", return_value=self.APPROVED) as ask:
                    self.assertIsNone(plugin._on_pre_tool_call(tool_name="patch", args=args, session_id="s1", turn_id=f"t-patch-{index}"))
                rules.assert_not_called()
                ask.assert_called_once()
            body, _ = self._judged("patch", {"mode": "replace", "path": "/work/src/a.ts", "old_string": "a", "new_string": "b"})
            self.assertEqual(body["toolInputs"], [{"path": "/work/src/a.ts", "mode": "replace"}])
            body, _ = self._judged("patch", {"path": "/work/src/a.ts", "old_string": "a", "new_string": "b"}, "t-replace-default")
            self.assertEqual(body["toolInputs"], [{"path": "/work/src/a.ts"}])

    def test_a_retry_waiting_on_its_question_keeps_waiting_without_asking_the_rules_again(self):
        call = {"tool_name": "terminal", "args": {"command": "ssh deploy@10.0.0.5 uptime"}, "session_id": "s1", "turn_id": "t1"}
        with mock.patch.object(api, "request_gate", return_value={"kind": "ask"}) as rules, \
                mock.patch.object(api, "ask_user", return_value=self.PENDING) as ask, \
                mock.patch.object(api, "wait_for_answer", return_value=self.PENDING) as wait:
            first = plugin._on_pre_tool_call(**call)
            wait.return_value = {"answered": True, "value": "yes"}
            retried = plugin._on_pre_tool_call(**call)
        self.assertIn("exactly the same arguments", first["message"])
        self.assertIsNone(retried)
        self.assertEqual((rules.call_count, ask.call_count), (1, 1))


class OutboundRedactionTest(unittest.TestCase):
    def setUp(self):
        reset_state()

    def test_gate_egress_forces_host_redaction_before_truncation(self):
        secret = "sk-" + "s" * 300
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = mock.Mock(
            side_effect=lambda text, *, force, redact_url_credentials: text.replace(secret, "[redacted]")
        )
        redactor.redact_for_egress = mock.Mock(side_effect=str)
        env = {"PUSHARY_API_KEY": "test-key", "PUSHARY_GATE_TOOLS": "terminal"}
        with mock.patch.dict("sys.modules", {"agent": types.ModuleType("agent"), "agent.redact": redactor}), \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(host, "_config", return_value={}), \
                mock.patch.object(api, "request_gate", return_value={"kind": "ask"}) as rules, \
                mock.patch.object(api, "ask_user", return_value={"correlationId": "c1", "answered": True, "value": "yes"}) as ask:
            args = {"command": secret + " command"}
            self.assertIsNone(plugin._on_pre_tool_call("terminal", args))
            outbound = ask.call_args.kwargs
            for field in ("context", "action_body", "tool_target"):
                self.assertIn("[redacted]", outbound[field])
                self.assertNotIn(secret[:100], outbound[field])
            rules.assert_not_called()
        self.assertTrue(redactor.redact_sensitive_text.called)
        for call in redactor.redact_sensitive_text.call_args_list:
            self.assertIs(call.kwargs["force"], True)
            self.assertIs(call.kwargs["redact_url_credentials"], True)
        self.assertEqual(redactor.redact_for_egress.call_count, redactor.redact_sensitive_text.call_count)

    def test_missing_or_failed_redactor_never_returns_raw_detail(self):
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = mock.Mock(side_effect=RuntimeError("unavailable"))
        redactor.redact_for_egress = mock.Mock(side_effect=str)
        for module in (None, redactor):
            with self.subTest(module=module), \
                    mock.patch.dict("sys.modules", {"agent": types.ModuleType("agent"), "agent.redact": module}):
                self.assertEqual(plugin._summarize_args({"password": "private"}), "[redaction unavailable]")
                self.assertEqual(plugin._arg_target({"command": "private"}), "[redaction unavailable]")

    def test_host_without_egress_redaction_still_shows_redacted_detail(self):
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = mock.Mock(
            side_effect=lambda text, *, force, redact_url_credentials: text.replace("sk-private", "[redacted]")
        )
        with mock.patch.dict("sys.modules", {"agent": types.ModuleType("agent"), "agent.redact": redactor}):
            self.assertEqual(
                plugin._summarize_args({"command": "git push --force origin main"}),
                "command: git push --force origin main",
            )
            self.assertEqual(plugin._summarize_args({"token": "sk-private"}), "token: [redacted]")
            self.assertEqual(plugin._arg_target({"command": "git push --force origin main"}), "git push")


class DecisionFieldTest(unittest.TestCase):
    def setUp(self):
        reset_state()

    def test_a_camelcase_typo_is_rejected_rather_than_silently_dropped(self):
        with self.assertRaises(TypeError):
            api._with_decision_fields({}, {"toolName": "terminal"})

    def test_ask_user_sends_the_live_wait_end_as_call_window_ends_at(self):
        with mock.patch.object(api, "_mcp_call", return_value={}) as call:
            api.ask_user("Allow?", wait=False, call_window_ends_at="2026-12-12T10:00:30.000Z")
            api.ask_user("Allow?", wait=False)
        sent, unset = (recorded.args[1] for recorded in call.call_args_list)
        self.assertEqual(sent["callWindowEndsAt"], "2026-12-12T10:00:30.000Z")
        self.assertNotIn("waitEndsAt", sent)
        self.assertNotIn("callWindowEndsAt", unset)

    def test_a_notification_may_not_send_fields_that_tool_does_not_accept(self):
        with self.assertRaises(TypeError):
            api._with_decision_fields({}, {"tool_name": "terminal"}, api.IDENTITY_PARAM_NAMES)

    def test_session_notifications_send_only_what_send_notification_accepts(self):
        env = {"PUSHARY_API_KEY": "pk_test.sk_test", "PUSHARY_AUTO_NOTIFY_SESSION_END": "1"}
        captured = {}

        def fake_notify(title, body, **kwargs):
            captured.update(kwargs)
            return {"sent": 1}

        with mock.patch.dict(os.environ, env), \
                mock.patch.object(api, "agent_event", return_value={}), \
                mock.patch.object(api, "send_notification", fake_notify):
            plugin._on_post_tool_call("terminal", {}, "x", 1, status="error", error_message="boom")
            plugin._on_session_finalize(session_id="s1")
        self.assertTrue(captured)
        self.assertEqual(
            set(captured) - {"agent_name", "context"},
            set(),
            "send_notification only takes agentName, context, sessionId and machineId",
        )

    def test_identity_is_attached_without_the_caller_asking(self):
        identity.remember_session("sess-1")
        params = api._with_decision_fields({}, {"tool_name": "terminal"})
        self.assertEqual(params["toolName"], "terminal")
        self.assertEqual(params["sessionId"], "sess-1")
        self.assertTrue(params["machineId"])

    def test_an_explicit_session_wins_over_the_remembered_one(self):
        identity.remember_session("sess-1")
        params = api._with_decision_fields({}, {"session_id": "sess-2"})
        self.assertEqual(params["sessionId"], "sess-2")

    def test_tools_forward_decision_fields_from_their_schema_names(self):
        captured = {}
        with mock.patch.object(api, "ask_user", side_effect=lambda *a, **kw: captured.update(kw) or {"correlationId": "c1", "answered": True}):
            tools.pushary_ask({"question": "?", "tool_name": "terminal", "intent": "ship it"})
        self.assertEqual(captured["tool_name"], "terminal")
        self.assertEqual(captured["intent"], "ship it")

    def test_propose_scope_refuses_without_a_session_rather_than_faking_one(self):
        result = json.loads(tools.pushary_propose_scope({"done_when": "tests pass"}))
        self.assertIn("error", result)

    def test_propose_scope_uses_the_running_hermes_session(self):
        identity.remember_session("sess-9")
        captured = {}
        with mock.patch.object(api, "propose_scope", side_effect=lambda *a, **kw: captured.update(done=a, kw=kw) or {"ratified": True}):
            result = json.loads(tools.pushary_propose_scope({"done_when": "tests pass"}))
        self.assertTrue(result["ratified"])
        self.assertEqual(captured["done"], ("tests pass", "sess-9"))


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


IDENTITY_REDACTOR = types.ModuleType("agent.redact")
IDENTITY_REDACTOR.redact_sensitive_text = lambda text, *, force, redact_url_credentials: text
IDENTITY_REDACTOR.redact_for_egress = str

LONG_COMMAND_WITH_A_DESTRUCTIVE_TAIL = "echo building the project now\n" * 200 + "rm -rf ./build"


class ActionBodyCutTest(unittest.TestCase):
    def setUp(self):
        reset_state()

    def _approval_body(self, command):
        request = FakeRequest()
        request.command = command
        captured = {}
        with mock.patch.object(api, "ask_user", side_effect=lambda **kw: captured.update(kw) or {"correlationId": "c1"}), \
                mock.patch.object(api, "wait_for_answer", return_value={"answered": True, "value": "Deny"}):
            approval.present(request)
        return captured["action_body"]

    def _gated_call_fields(self, args, tool_name="terminal"):
        captured = {}

        def fake_ask(question, **fields):
            captured.update(fields)
            return {"correlationId": "c1", "answered": True, "value": "yes"}

        env = {"PUSHARY_API_KEY": "pk_test.sk_test", "PUSHARY_GATE_TOOLS": f"terminal,{tool_name}"}
        with mock.patch.dict("sys.modules", {"agent": types.ModuleType("agent"), "agent.redact": IDENTITY_REDACTOR}), \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(host, "_config", return_value={}), \
                mock.patch.object(api, "ask_user", fake_ask):
            self.assertIsNone(plugin._on_pre_tool_call(tool_name, args))
        return captured

    def test_a_command_within_the_limit_is_sent_unchanged(self):
        self.assertEqual(self._approval_body("rm -rf build && git push --force origin main"),
                         "rm -rf build && git push --force origin main")

    def test_a_command_of_exactly_the_limit_is_sent_unchanged_and_unmarked(self):
        command = "a" * approval.ACTION_BODY_MAX
        body = self._approval_body(command)
        self.assertEqual(body, command)
        self.assertFalse(body.endswith(approval.ACTION_BODY_TRUNCATION_MARKER))

    def test_a_longer_command_is_cut_to_the_limit_and_ends_with_the_marker_the_server_reads(self):
        body = self._approval_body(LONG_COMMAND_WITH_A_DESTRUCTIVE_TAIL)
        self.assertTrue(body.endswith(approval.ACTION_BODY_TRUNCATION_MARKER))
        self.assertEqual(utf16_length(body), approval.ACTION_BODY_MAX)
        self.assertTrue(LONG_COMMAND_WITH_A_DESTRUCTIVE_TAIL.startswith(body[:-len(approval.ACTION_BODY_TRUNCATION_MARKER)]))
        self.assertNotIn("rm -rf", body)

    def test_one_character_past_the_limit_is_marked(self):
        body = self._approval_body("a" * (approval.ACTION_BODY_MAX + 1))
        self.assertTrue(body.endswith(approval.ACTION_BODY_TRUNCATION_MARKER))
        self.assertEqual(utf16_length(body), approval.ACTION_BODY_MAX)

    def test_an_emoji_counts_as_two_toward_the_limit_as_in_the_cli_cut(self):
        fits = "\U0001F600" * (approval.ACTION_BODY_MAX // 2)
        self.assertEqual(self._approval_body(fits), fits)
        body = self._approval_body(fits + "\U0001F600")
        self.assertTrue(body.endswith(approval.ACTION_BODY_TRUNCATION_MARKER))
        self.assertLessEqual(utf16_length(body), approval.ACTION_BODY_MAX)
        self.assertTrue(fits.startswith(body[:-len(approval.ACTION_BODY_TRUNCATION_MARKER)]))

    def test_a_gated_call_sends_its_arguments_whole_when_they_fit(self):
        self.assertEqual(self._gated_call_fields({"command": "ls -la"})["action_body"], "command: ls -la")

    def test_a_gated_call_with_a_long_command_sends_it_cut_with_the_marker_the_server_reads(self):
        captured = self._gated_call_fields({"command": LONG_COMMAND_WITH_A_DESTRUCTIVE_TAIL})
        body = captured["action_body"]
        self.assertTrue(body.endswith(approval.ACTION_BODY_TRUNCATION_MARKER))
        self.assertEqual(utf16_length(body), approval.ACTION_BODY_MAX)
        self.assertTrue(("command: " + LONG_COMMAND_WITH_A_DESTRUCTIVE_TAIL).startswith(body[:-len(approval.ACTION_BODY_TRUNCATION_MARKER)]))
        self.assertLessEqual(len(captured["context"]), 500)

    def test_a_gated_call_to_another_tool_sends_only_the_short_summary_of_its_arguments(self):
        args = {"path": "notes.md", "content": "a" * 300 + " sk-tail-past-the-summary"}
        captured = self._gated_call_fields(args, tool_name="write_file")
        self.assertEqual(captured["action_body"], "path: notes.md\ncontent: " + "a" * 191 + "…")
        self.assertEqual(captured["action_body"], captured["context"])
        self.assertNotIn("sk-tail-past-the-summary", captured["action_body"])
        self.assertFalse(captured["action_body"].endswith(approval.ACTION_BODY_TRUNCATION_MARKER))


class TransportTimeoutTests(unittest.TestCase):
    def test_blocking_questions_keep_their_poll_window_but_withdrawal_is_bounded(self):
        with mock.patch.object(api, "_get_api_key", return_value="pk_test.sk_test"), mock.patch.object(api.urllib.request, "urlopen", side_effect=OSError("offline")) as send:
            for name, params, expected in [
                ("wait_for_answer", {"timeoutMs": 50000}, 52),
                ("ask_user", {"wait": True, "timeoutMs": 30000}, 32),
                ("propose_scope", {"timeoutMs": 30000}, 32),
                ("ask_user", {"wait": False}, 10),
                ("cancel_question", {}, 4),
            ]:
                api._mcp_call(name, params)
                self.assertEqual(send.call_args.kwargs["timeout"], expected)


class BadlyPastedKeyTests(unittest.TestCase):
    MALFORMED_KEYS = ("pk_fake.sk_fa\nke", "pk_fake.sk_fa\r\nke", "pk_fake.sk_fa ke", "pk_fake.sk_fa\u2026ke")

    def setUp(self):
        reset_state()
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        unreachable = mock.patch.multiple(api, BASE_URL="http://127.0.0.1:9", SERVER_BASE="http://127.0.0.1:9/api/v1/server")
        unreachable.start()
        self.addCleanup(unreachable.stop)

    def assert_refused_without_the_key(self, text):
        self.assertIn("PUSHARY_API_KEY has a space", text)
        self.assertNotIn("sk_fa", text)
        self.assertNotIn("pk_fake", text)

    def test_the_model_reads_what_is_wrong_but_never_the_key(self):
        for key in self.MALFORMED_KEYS:
            os.environ["PUSHARY_API_KEY"] = key
            with self.subTest(key=key):
                self.assert_refused_without_the_key(api._mcp_call("list_questions", {})["error"])
                self.assert_refused_without_the_key(api._rest_call("GET", "/decisions/d")["error"])
                self.assert_refused_without_the_key(api.agent_event("user_prompt", "session-1")["error"])

    def test_the_agent_bus_fails_without_the_key(self):
        os.environ["PUSHARY_API_KEY"] = self.MALFORMED_KEYS[0]
        with mock.patch.object(agent_bus, "is_available", return_value=True), \
                mock.patch.object(agent_bus, "helper_commands", return_value=[["pushary-bus"]]), \
                mock.patch.object(agent_bus, "_connect_helper", side_effect=AssertionError("started")):
            with self.assertRaises(agent_bus.BusError) as raised:
                agent_bus._start_helper()
        self.assert_refused_without_the_key(str(raised.exception))

    def test_a_gated_tool_stays_blocked(self):
        os.environ["PUSHARY_GATE_TOOLS"] = "terminal"
        for key in self.MALFORMED_KEYS:
            os.environ["PUSHARY_API_KEY"] = key
            with self.subTest(key=key):
                self.assertTrue(api.is_configured())
                self.assertEqual(plugin._on_pre_tool_call(tool_name="terminal", args={"command": "rm notes.md"}, session_id="session-1")["action"], "block")

    def test_blank_space_around_the_key_is_ignored(self):
        sent = []

        def refuse(request, *args, **kwargs):
            sent.append(request.get_header("Authorization"))
            raise OSError("offline")

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"apiKey": "pk_fake.sk_fake\n"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PUSHARY_CONFIG_FILE": str(config)}), \
                    mock.patch.object(installation, "follows_catalog_rules", return_value=False), \
                    mock.patch.object(api.urllib.request, "urlopen", refuse):
                api._mcp_call("list_questions", {})
                os.environ["PUSHARY_API_KEY"] = " pk_fake.sk_fake\r\n"
                api._mcp_call("list_questions", {})
        self.assertEqual(sent, ["Bearer pk_fake.sk_fake"] * 2)

    def test_only_blank_space_counts_as_no_key(self):
        os.environ["PUSHARY_API_KEY"] = " \n"
        with mock.patch.object(installation, "follows_catalog_rules", return_value=True):
            self.assertFalse(api.is_configured())


def write_install_marker(directory, **fields):
    marker = {"owner": "pushary", "installedBy": "cli", "version": "0.8.0", "routeQuestions": True}
    marker.update(fields)
    (Path(directory) / installation.INSTALL_MARKER_FILE).write_text(json.dumps(marker), encoding="utf-8")


class QuestionRoutingTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.plugin_directory = directory.name
        patched = mock.patch.object(installation, "PLUGIN_DIRECTORY", Path(directory.name))
        patched.start()
        self.addCleanup(patched.stop)
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)

    def test_clarify_goes_to_pushary_when_pushary_setup_installed_this_copy(self):
        write_install_marker(self.plugin_directory)
        result = plugin._on_pre_tool_call(tool_name="clarify", args={"question": "Which branch?"})
        self.assertEqual(result["action"], "block")
        self.assertIn("pushary_ask", result["message"])

    def test_clarify_stays_with_hermes_for_a_copy_pushary_setup_did_not_install(self):
        self.assertIsNone(plugin._on_pre_tool_call(tool_name="clarify", args={}))

    def test_clarify_stays_with_hermes_when_setup_chose_not_to_route_questions(self):
        write_install_marker(self.plugin_directory, routeQuestions=False)
        self.assertIsNone(plugin._on_pre_tool_call(tool_name="clarify", args={}))

    def test_clarify_stays_with_hermes_without_a_key_to_ask_with(self):
        write_install_marker(self.plugin_directory)
        os.environ.pop("PUSHARY_API_KEY", None)
        with mock.patch.object(api, "_configured_key", return_value=None):
            self.assertIsNone(plugin._on_pre_tool_call(tool_name="clarify", args={}))

    def test_a_marker_another_tool_wrote_is_ignored(self):
        write_install_marker(self.plugin_directory, owner="someone-else")
        self.assertIsNone(plugin._on_pre_tool_call(tool_name="clarify", args={}))

    def test_the_prompt_names_pushary_ask_only_when_questions_are_routed(self):
        self.assertNotIn("not clarify", plugin.system_prompt_section())
        write_install_marker(self.plugin_directory)
        self.assertIn("pushary_ask, not clarify", plugin.system_prompt_section())


def hermes_secret_scope(get_secret):
    package = types.ModuleType("agent")
    module = types.ModuleType("agent.secret_scope")
    module.get_secret = get_secret
    package.secret_scope = module
    return mock.patch.dict("sys.modules", {"agent": package, "agent.secret_scope": module})


def secret_scope_refusal(name, default=None):
    raise RuntimeError("no profile scope")


class CatalogRulesTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.use_plugin_directory(self.root / "plugins" / "pushary")
        config = self.root / "config.json"
        config.write_text(json.dumps({"apiKey": "pk_from_pushary_config"}), encoding="utf-8")
        environment = mock.patch.dict(os.environ, {"PUSHARY_CONFIG_FILE": str(config)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("PUSHARY_API_KEY", None)
        without_secret_scopes = mock.patch.dict("sys.modules", {"agent": None, "agent.secret_scope": None})
        without_secret_scopes.start()
        self.addCleanup(without_secret_scopes.stop)

    def use_plugin_directory(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        patched = mock.patch.object(installation, "PLUGIN_DIRECTORY", directory)
        patched.start()
        self.addCleanup(patched.stop)
        self.plugin_directory = directory

    def test_a_catalog_copy_never_reads_the_pushary_config_file(self):
        self.assertTrue(installation.follows_catalog_rules())
        self.assertFalse(api.is_configured())

    def test_a_copy_pushary_installed_reads_the_pushary_config_file(self):
        write_install_marker(self.plugin_directory)
        self.assertFalse(installation.follows_catalog_rules())
        self.assertEqual(api._configured_key(), "pk_from_pushary_config")

    def test_a_pip_copy_reads_the_pushary_config_file(self):
        self.use_plugin_directory(self.root / "site-packages" / "pushary_plugin")
        self.assertFalse(installation.follows_catalog_rules())
        self.assertEqual(api._configured_key(), "pk_from_pushary_config")

    def test_a_catalog_copy_reads_the_key_hermes_runs_with(self):
        os.environ["PUSHARY_API_KEY"] = "pk_from_process"
        self.assertEqual(api._configured_key(), "pk_from_process")

    def test_the_key_comes_from_the_hermes_profile_when_hermes_scopes_secrets(self):
        os.environ["PUSHARY_API_KEY"] = "pk_from_process"
        with hermes_secret_scope(lambda name, default=None: "pk_from_profile" if name == api.API_KEY_VARIABLE else default):
            self.assertEqual(api._configured_key(), "pk_from_profile")

    def test_a_refused_secret_leaves_a_catalog_copy_without_a_key(self):
        os.environ["PUSHARY_API_KEY"] = "pk_from_process"
        with hermes_secret_scope(secret_scope_refusal):
            self.assertFalse(api.is_configured())

    def test_a_refused_secret_leaves_a_copy_pushary_installed_on_the_pushary_config_file(self):
        write_install_marker(self.plugin_directory)
        with hermes_secret_scope(secret_scope_refusal):
            self.assertEqual(api._configured_key(), "pk_from_pushary_config")

    def test_a_catalog_copy_never_reports_that_it_loaded(self):
        os.environ["PUSHARY_API_KEY"] = "pk_from_process"
        plugin._plugin_activity.update(attempted=False)
        with mock.patch.object(api, "report_plugin_active") as report:
            self.assertIsNone(plugin._report_plugin_active_once("session-1"))
        report.assert_not_called()

    def test_a_copy_pushary_installed_reports_once_that_it_loaded(self):
        write_install_marker(self.plugin_directory)
        os.environ["PUSHARY_API_KEY"] = "pk_from_process"
        plugin._plugin_activity.update(attempted=False)
        with mock.patch.object(api, "report_plugin_active") as report:
            plugin._report_plugin_active_once("session-1").join(1)
        report.assert_called_once_with("session-1")


class LoadRecordTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        patched = mock.patch.dict(os.environ, {"HERMES_HOME": directory.name})
        patched.start()
        self.addCleanup(patched.stop)

    def own_record(self):
        record_path = installation.load_records_directory(self.home) / f"{os.getpid()}.json"
        return json.loads(record_path.read_text(encoding="utf-8"))

    def test_registering_records_which_plugin_loaded_in_this_process(self):
        plugin.register(FakeCtx())
        record = self.own_record()
        self.assertEqual(record["pid"], os.getpid())
        self.assertEqual(record["pluginVersion"], installation.plugin_version())
        self.assertTrue(record["approvalTransport"])

    def test_a_host_that_refuses_the_transport_is_recorded_as_such(self):
        plugin.register(LegacyCtx())
        self.assertFalse(self.own_record()["approvalTransport"])

    def test_week_old_records_from_exited_processes_are_pruned(self):
        directory = installation.load_records_directory(self.home)
        directory.mkdir(parents=True)
        stale = directory / "11.json"
        recent = directory / "12.json"
        stale.write_text("{}", encoding="utf-8")
        recent.write_text("{}", encoding="utf-8")
        now = 2_000_000_000
        os.utime(stale, (now - installation.LOAD_RECORD_RETENTION_SECONDS - 1,) * 2)
        os.utime(recent, (now - 60,) * 2)
        with mock.patch.object(installation, "process_is_running", return_value=False):
            installation.record_plugin_load(True, home=self.home, pid=13, now=now)
        self.assertFalse(stale.exists())
        self.assertTrue(recent.exists())
        self.assertTrue((directory / "13.json").exists())

    def test_a_week_old_record_of_a_gateway_still_running_is_kept(self):
        directory = installation.load_records_directory(self.home)
        directory.mkdir(parents=True)
        gateway = directory / "21.json"
        gateway.write_text("{}", encoding="utf-8")
        now = 2_000_000_000
        os.utime(gateway, (now - installation.LOAD_RECORD_RETENTION_SECONDS - 1,) * 2)
        with mock.patch.object(installation, "process_is_running", side_effect=lambda pid: pid == 21):
            installation.record_plugin_load(True, home=self.home, pid=22, now=now)
        self.assertTrue(gateway.exists())

    def test_this_process_counts_as_running(self):
        self.assertTrue(installation.process_is_running(os.getpid()))

    def test_an_unwritable_home_never_breaks_registration(self):
        blocker = self.home / "not-a-directory"
        blocker.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(blocker)}):
            self.assertIsNone(installation.record_plugin_load(True))
            plugin.register(FakeCtx())


class PluginVersionTest(unittest.TestCase):
    def test_the_manifest_package_and_readme_name_one_version(self):
        root = Path(__file__).resolve().parent.parent
        version = installation.plugin_version()
        self.assertTrue(version)
        self.assertIn(f'version = "{version}"', (root / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn(f"hermes-plugin-pushary=={version}", (root / "README.md").read_text(encoding="utf-8"))

    def test_session_events_send_no_versions(self):
        reset_state()
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with mock.patch.object(api, "_get_api_key", return_value="pk_test.sk_test"), \
                mock.patch.object(installation, "LOADED_HERMES_VERSION", "0.22.2"), \
                mock.patch.object(api.urllib.request, "urlopen", return_value=response) as send:
            api.agent_event("session_start", "s1")
        payload = json.loads(send.call_args.args[0].data.decode("utf-8"))
        self.assertNotIn("adapterVersion", payload)
        self.assertNotIn("agentVersion", payload)

    def test_a_host_that_will_not_say_its_version_sends_no_version_field(self):
        response = mock.MagicMock()
        response.__enter__.return_value.status = 200
        with mock.patch.object(api, "_get_api_key", return_value="pk_test.sk_test"), \
                mock.patch.object(installation, "LOADED_HERMES_VERSION", None), \
                mock.patch.object(api.urllib.request, "urlopen", return_value=response) as send:
            api.report_plugin_active("s1")
        payload = json.loads(send.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["adapterVersion"], installation.LOADED_PLUGIN_VERSION)
        self.assertNotIn("agentVersion", payload)


class PluginActivityTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        plugin._plugin_activity.update(attempted=False)
        self.addCleanup(plugin._plugin_activity.update, attempted=True)
        os.environ["PUSHARY_API_KEY"] = "pk_test.sk_test"
        self.addCleanup(os.environ.pop, "PUSHARY_API_KEY", None)

    def test_the_first_session_reports_the_plugin_once_per_process(self):
        with mock.patch.object(api, "report_plugin_active", return_value=False) as report:
            first = plugin._report_plugin_active_once("s1")
            second = plugin._report_plugin_active_once("s2")
            first.join(timeout=5)
        self.assertIsNone(second)
        report.assert_called_once_with("s1")

    def test_session_start_never_waits_for_the_report(self):
        sent = threading.Event()
        release = threading.Event()

        def slow_report(session_id):
            sent.set()
            release.wait(timeout=5)

        with mock.patch.object(api, "agent_event", return_value={}), \
                mock.patch.object(api, "report_plugin_active", side_effect=slow_report):
            started = time.monotonic()
            plugin._on_session_start(session_id="s1")
            waited = time.monotonic() - started
            self.assertTrue(sent.wait(timeout=5))
            release.set()
        self.assertLess(waited, 1)

    def test_the_report_is_the_activation_beacon_with_versions(self):
        response = mock.MagicMock()
        response.__enter__.return_value.status = 200
        with mock.patch.object(api.urllib.request, "urlopen", return_value=response) as send:
            self.assertTrue(api.report_plugin_active("s1"))
        payload = json.loads(send.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["event"], "agent_hook_active")
        self.assertEqual(payload["agentType"], "hermes")
        self.assertEqual(payload["adapterVersion"], installation.LOADED_PLUGIN_VERSION)
        self.assertEqual(send.call_args.kwargs["timeout"], api.PLUGIN_ACTIVE_TIMEOUT_SECONDS)

    def test_an_offline_report_fails_quietly(self):
        with mock.patch.object(api.urllib.request, "urlopen", side_effect=OSError("offline")):
            self.assertFalse(api.report_plugin_active("s1"))


class SharedMachineIdTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "machine-id"

    def test_uses_the_machine_id_the_cli_and_mac_app_share(self):
        self.path.write_text("dc669fbe-6c5a-4915-9bd0-e5888047a2e0\n", encoding="utf-8")
        with mock.patch.object(identity, "SHARED_MACHINE_ID_FILE", self.path):
            self.assertEqual(identity.machine_id(), "dc669fbe-6c5a-4915-9bd0-e5888047a2e0")

    def test_a_malformed_shared_id_falls_back_to_the_hostname_hash(self):
        self.path.write_text("not a machine id\n", encoding="utf-8")
        with mock.patch.object(identity, "SHARED_MACHINE_ID_FILE", self.path):
            self.assertEqual(identity.machine_id(), identity.hostname_machine_id())

    def test_no_shared_id_falls_back_to_the_hostname_hash(self):
        with mock.patch.object(identity, "SHARED_MACHINE_ID_FILE", self.path):
            self.assertEqual(identity.machine_id(), identity.hostname_machine_id())


if __name__ == "__main__":
    unittest.main()
