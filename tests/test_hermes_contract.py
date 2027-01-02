import contextvars
import http.server
import inspect
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import pushary_plugin as plugin
from pushary_plugin import api, approval, approval_coverage, approval_ledger, desktop_contract, gate, host, identity, installation, turn_origin

SANDBOX_HERMES_HOME = tempfile.TemporaryDirectory(prefix="pushary-hermes-home-")


HERMES_REQUIRED = os.environ.get("PUSHARY_REQUIRE_HERMES") == "1"


def setUpModule():
    if HERMES_REQUIRED and hermes_plugins is None:
        raise RuntimeError(f"PUSHARY_REQUIRE_HERMES=1 but Hermes is not importable: {HERMES_IMPORT_ERROR}")
    os.environ["HERMES_HOME"] = SANDBOX_HERMES_HOME.name


def tearDownModule():
    os.environ.pop("HERMES_HOME", None)
    SANDBOX_HERMES_HOME.cleanup()

# What this plugin assumes about the host it runs inside.
#
# The rest of the suite proves the plugin behaves; this proves the assumptions it
# behaves ON are still true. Every one of them was read out of Hermes' source by
# hand once, and a hand reading is only true on the day it happened. The gate
# waited 55s against a 30s host budget for as long as it did because nothing here
# compared the two.
#
# The same idea as `bun run conformance` for Claude and Codex, and much less
# work: those lock their surface in a minified bundle and a Rust string table, so
# reading it means scanning bytes. Hermes is Python on the same machine, so the
# contract can simply be imported.
#
# Skipped where Hermes is not installed, which includes CI. That is honest rather
# than useless: it runs on the machine of anyone who has Hermes, which is anyone
# who can break this plugin. Run it deliberately after a Hermes upgrade.

try:
    from hermes_cli import plugins as hermes_plugins

    HERMES_IMPORT_ERROR = None
except Exception as exc:
    hermes_plugins = None
    HERMES_IMPORT_ERROR = exc

requires_hermes = unittest.skipIf(
    hermes_plugins is None,
    f"Hermes is not importable from this interpreter ({HERMES_IMPORT_ERROR})",
)

# The hook-callback timeout arrived after 0.20.5. Both generations are live, so
# the contract is version-aware rather than pinned to the newer one.
def _hook_timeout_module():
    if hermes_plugins is None:
        return None
    try:
        from hermes_cli import plugins_dispatch
    except Exception:
        plugins_dispatch = None
    for module in (plugins_dispatch, hermes_plugins):
        if module is not None and hasattr(module, "_HOOK_TIMEOUT_FAIL_CLOSED_HOOKS"):
            return module
    return None


HOOK_TIMEOUTS = _hook_timeout_module()
BOUNDS_HOOKS = HOOK_TIMEOUTS is not None

requires_bounded_hooks = unittest.skipUnless(
    BOUNDS_HOOKS, "this Hermes runs plugin hooks to completion"
)


class _SlowPushary:
    def __init__(self, create_seconds, answer_seconds):
        self.created = 0
        answered_at = time.monotonic() + answer_seconds
        slow = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                call = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["params"]
                if call["name"] == "ask_user":
                    slow.created += 1
                    time.sleep(create_seconds)
                reply = {"correlationId": "c1", "answered": False, "nextAction": "wait_for_answer"}
                if call["name"] == "wait_for_answer" and time.monotonic() >= answered_at:
                    reply = {"answered": True, "value": "yes"}
                body = json.dumps({"result": {"content": [{"text": json.dumps(reply)}]}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return None

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


@requires_hermes
class BackgroundWorkContractTest(unittest.TestCase):
    def test_hermes_answers_whether_a_turn_left_background_work(self):
        self.assertEqual(host.background_work_left("no-such-session", "no-such-task"), 0)

    def test_a_running_delegation_counts_as_background_work(self):
        background = host._first_importable(host.DELEGATION_MODULES)
        with mock.patch.dict(background._records, {"d1": {"status": "running", "parent_session_id": "s1"}}):
            self.assertEqual(host.background_work_left("s1", "t1"), 1)
            self.assertEqual(host.background_work_left("s2", "t1"), 0)

    def test_hermes_says_which_replies_are_silent_on_purpose(self):
        self.assertTrue(host.says_nothing_on_purpose("[SILENT]"))
        for reply in ("All done.", "", None):
            self.assertFalse(host.says_nothing_on_purpose(reply))

    def test_hermes_names_the_background_results_we_mark(self):
        from gateway.platforms.event import TURN_ORIGINS, MessageEvent
        from gateway.session_context import clear_session_vars, set_session_vars

        self.assertLessEqual(turn_origin.BACKGROUND_PRODUCERS, TURN_ORIGINS)
        self.addCleanup(turn_origin.remember_host, None)
        turn_origin.remember_host(hermes_plugins.PluginContext.__new__(hermes_plugins.PluginContext))

        def origin_of_a_turn_by(producer):
            event = MessageEvent(text="[done]")
            event.set_turn_origin(producer)
            tokens = set_session_vars(platform="local", chat_id="s", session_key="s", session_id="s", turn_event=event)
            try:
                return turn_origin.prompt_origin([])
            finally:
                clear_session_vars(tokens)

        for producer in turn_origin.BACKGROUND_PRODUCERS:
            self.assertEqual(contextvars.Context().run(origin_of_a_turn_by, producer), turn_origin.BACKGROUND_WORK)
        self.assertIsNone(contextvars.Context().run(origin_of_a_turn_by, None))

    def test_hermes_labels_the_background_results_we_mark_in_the_terminal(self):
        from agent.completion_notices import rendering

        delegation = rendering.TimelineNotification.for_delegation("[done]", {"type": "async_delegation"})
        self.assertEqual(
            {rendering.PROCESS_COMPLETE_DISPLAY_KIND, delegation.display_kind}, turn_origin.BACKGROUND_MESSAGE_LABELS
        )


@requires_hermes
class GatedCallContractTest(unittest.TestCase):
    PENDING = {"correlationId": "c1", "answered": False, "nextAction": "wait_for_answer"}

    def setUp(self):
        gate._questions.clear()
        gate._ended_turns.clear()
        self.addCleanup(gate._questions.clear)
        self.addCleanup(gate._ended_turns.clear)
        rules_unavailable = mock.patch.object(api, "request_gate", return_value=None)
        rules_unavailable.start()
        self.addCleanup(rules_unavailable.stop)

    def test_a_call_the_shared_rules_allow_runs_with_no_question(self):
        call = {"tool_name": "terminal", "args": {"command": "cd src && ls -la"}, "session_id": "s1", "turn_id": "t1"}
        with mock.patch.dict(os.environ, {"PUSHARY_GATE_TOOLS": "terminal", "PUSHARY_API_KEY": "pk_test.sk_test"}), \
                mock.patch.object(api, "request_gate", return_value={"kind": "allow", "source": "allowlist"}) as rules, \
                mock.patch.object(api, "ask_user", side_effect=AssertionError("a ruled call must not be asked")):
            allowed = self._hermes().invoke_hook("pre_tool_call", **call, tool_call_id="c1")
        self.assertEqual(allowed, [])
        self.assertEqual(rules.call_args.args[0]["toolInputs"], [{"command": "cd src && ls -la"}])

    def test_a_command_hermes_redaction_changes_is_never_judged_by_the_rules(self):
        commands = (
            "cd src && GITHUB_TOKEN=ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8" + " ls",
            "echo '-----BEGIN RSA PRIVATE KEY-----'; rm -rf ~/x; echo '-----END RSA PRIVATE KEY-----'",
            "echo Authorization: Bearer $(rm${IFS}-rf${IFS}~/x)",
            "cat a --password=x;rm -rf ~/x",
        )
        approved = {"correlationId": "c1", "answered": True, "value": "yes"}
        for index, command in enumerate(commands):
            call = {"tool_name": "terminal", "args": {"command": command}, "session_id": "s1", "turn_id": f"t-redacted-{index}"}
            with self.subTest(command), \
                    mock.patch.dict(os.environ, {"PUSHARY_GATE_TOOLS": "terminal", "PUSHARY_API_KEY": "pk_test.sk_test"}), \
                    mock.patch.object(api, "request_gate", return_value={"kind": "allow", "source": "allowlist"}) as rules, \
                    mock.patch.object(api, "ask_user", return_value=approved) as ask:
                self._hermes().invoke_hook("pre_tool_call", **call, tool_call_id=f"c-{index}")
            rules.assert_not_called()
            ask.assert_called_once()

    def _hermes(self):
        manager = hermes_plugins.PluginManager()
        manager._hooks["pre_tool_call"] = [plugin._on_pre_tool_call]
        return manager

    def test_a_gated_call_is_asked_on_the_phone_and_the_same_call_collects_the_answer(self):
        config = {"security": {"approval": {"transport": "pushary"}}, "approvals": {"mode": "off"}}
        call = {"tool_name": "terminal", "args": {"command": "ls"}, "session_id": "s1"}
        hermes = self._hermes()
        with mock.patch.dict(os.environ, {"PUSHARY_GATE_TOOLS": "terminal", "PUSHARY_API_KEY": "pk_test.sk_test"}), \
                mock.patch.object(host, "_config", return_value=config), \
                mock.patch.object(host, "gate_budget_seconds", return_value=0.3), \
                mock.patch.object(api, "ask_user", return_value=self.PENDING) as ask, \
                mock.patch.object(api, "wait_for_answer", return_value=self.PENDING) as wait:
            blocked = hermes.invoke_hook("pre_tool_call", **call, tool_call_id="t1")
            wait.return_value = {"answered": True, "value": "yes"}
            allowed = hermes.invoke_hook("pre_tool_call", **call, tool_call_id="t2")
        self.assertEqual([directive["action"] for directive in blocked], ["block"])
        self.assertEqual(allowed, [])
        self.assertEqual(ask.call_count, 1)

    @requires_bounded_hooks
    def test_an_approval_slower_than_the_hook_limit_is_collected_and_never_suppresses_the_next_tool(self):
        limit = 1.0
        server = _SlowPushary(create_seconds=2.0, answer_seconds=3.0)
        self.addCleanup(server.close)
        call = {"tool_name": "terminal", "args": {"command": "ls"}, "session_id": "s1", "turn_id": "t1"}
        hermes = self._hermes()
        with mock.patch.dict(os.environ, {"PUSHARY_GATE_TOOLS": "terminal", "PUSHARY_API_KEY": "pk_test.sk_test"}), \
                mock.patch.object(host, "_config", return_value={"plugins": {"hook_callback_timeout": limit}}), \
                mock.patch.object(hermes_plugins, "_resolve_hook_callback_timeout", return_value=limit), \
                mock.patch.object(api, "BASE_URL", server.url):
            first = hermes.invoke_hook("pre_tool_call", **call, tool_call_id="c1")
            unrelated = hermes.invoke_hook("pre_tool_call", tool_name="read_file", args={}, session_id="s1", tool_call_id="c2")
            retries = 0
            while hermes.invoke_hook("pre_tool_call", **call, tool_call_id=f"r{retries}") and retries < 20:
                retries += 1
        self.assertIn("exactly the same arguments", first[0]["message"])
        self.assertEqual(unrelated, [])
        self.assertLess(retries, 20)
        self.assertEqual(server.created, 1)

    def test_a_gated_question_uses_the_profile_that_raised_it_and_its_own_wait(self):
        from agent import secret_scope

        seen = []

        def ask(question, **fields):
            seen.append((api._configured_key(), identity.session_id()))
            return {"correlationId": "c1", "answered": True, "value": "yes"}

        def turn(home):
            secret_scope.set_multiplex_context(True)
            secret_scope.set_secret_scope(
                {"PUSHARY_API_KEY": "work.key", "PUSHARY_GATE_TOOLS": "write_file", "PUSHARY_GATE_TIMEOUT_MS": "7000"},
                profile_home=home)
            return plugin._requested_gate_seconds(), plugin._on_pre_tool_call("write_file", {"path": "a"}, "s-work", "t1")

        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"PUSHARY_API_KEY": "launch.key"}), \
                mock.patch.object(api, "ask_user", ask), \
                mock.patch.object(secret_scope, "serves_routed_profile", return_value=True):
            result = contextvars.copy_context().run(turn, home)
        self.assertEqual(result, (7.0, None))
        self.assertEqual(seen, [("work.key", "s-work")])

    def test_a_profile_nobody_bound_is_never_read_as_an_empty_list(self):
        from agent import secret_scope

        def unbound():
            secret_scope.set_multiplex_context(True)
            return host.read_profile_setting("PUSHARY_GATE_TOOLS")

        with self.assertRaises(secret_scope.UnscopedSecretError):
            contextvars.copy_context().run(unbound)

    def test_an_approval_uses_the_profile_that_raised_it(self):
        from agent import secret_scope
        from hermes_cli.approval_transport import ApprovalRequest, invoke_approval_transport

        seen = {}

        def ask(**fields):
            seen.update(key=api._configured_key(), session=fields["session_id"])
            return {"correlationId": "c1", "answered": True, "value": "Allow once"}

        def turn(home):
            secret_scope.set_multiplex_context(True)
            secret_scope.set_secret_scope(
                {"PUSHARY_API_KEY": "work.key", "PUSHARY_GATE_TOOLS": "write_file"}, profile_home=home)
            request = ApprovalRequest.create(
                command="rm", description="d", pattern_key="k", pattern_keys=("k",), session_key="sk", surface="cli",
                allow_session=True, allow_permanent=True, timeout_seconds=20)
            plugin._on_pre_approval_request(
                surface=plugin.PUSHARY_TRANSPORT_SURFACE, request_id=request.request_id, session_id="s-work")
            return plugin._gated_tools(), invoke_approval_transport(approval.present, request, timeout_seconds=20)

        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"PUSHARY_API_KEY": "launch.key", "PUSHARY_GATE_TOOLS": "terminal"}), \
                mock.patch.object(api, "ask_user", side_effect=ask), \
                mock.patch.object(secret_scope, "serves_routed_profile", return_value=True):
            gated, result = contextvars.copy_context().run(turn, home)
        self.assertEqual(gated, {"terminal", "write_file"})
        self.assertEqual((result.choice, result.failure), ("once", None))
        self.assertEqual(seen, {"key": "work.key", "session": "s-work"})


@requires_hermes
class HookContractTest(unittest.TestCase):
    def test_every_hook_we_register_is_one_hermes_fires(self):
        registered = set(_registered_hooks())
        unknown = registered - set(hermes_plugins.VALID_HOOKS)
        self.assertEqual(unknown, set(), "Hermes no longer fires these")

    def test_we_agree_with_the_host_on_whether_it_bounds_the_hook(self):
        # This used to read `assertEqual(host.bounds_pre_tool_call(),
        # BOUNDS_HOOKS)`, and BOUNDS_HOOKS was the same hasattr on the same
        # private symbol that bounds_pre_tool_call asked. Both sides moved
        # together, so the one thing it existed to catch, that symbol being
        # renamed, was the one thing it could not fail on.
        #
        # Checked against the version instead, which moves independently of the
        # private name.
        version = host._hermes_version()
        if BOUNDS_HOOKS:
            self.assertTrue(host.bounds_pre_tool_call())
        elif version is not None and version > host.UNBOUNDED_THROUGH_VERSION:
            # No symbol on a Hermes newer than the one that gained the timeout.
            # That is a rename, and the plugin must still clamp.
            self.assertTrue(
                host.bounds_pre_tool_call(),
                "the private name moved and we concluded unbounded",
            )
        else:
            self.assertFalse(host.bounds_pre_tool_call())

    @requires_bounded_hooks
    def test_pre_tool_call_still_fails_closed_on_timeout(self):
        self.assertIn("pre_tool_call", HOOK_TIMEOUTS._HOOK_TIMEOUT_FAIL_CLOSED_HOOKS)

    @requires_bounded_hooks
    def test_session_finalize_is_still_unbounded(self):
        bounded = HOOK_TIMEOUTS._HOOK_TIMEOUT_BOUNDED_HOOKS
        fail_closed = HOOK_TIMEOUTS._HOOK_TIMEOUT_FAIL_CLOSED_HOOKS
        self.assertNotIn("on_session_finalize", bounded | fail_closed)

    @requires_bounded_hooks
    def test_the_hook_budget_we_clamp_to_matches_the_hosts_default(self):
        self.assertEqual(
            HOOK_TIMEOUTS._HOOK_CALLBACK_TIMEOUT_SECS,
            host.HOOK_TIMEOUT_DEFAULT_SECONDS,
        )
        self.assertEqual(
            HOOK_TIMEOUTS._MAX_HOOK_CALLBACK_TIMEOUT_SECS,
            host.HOOK_TIMEOUT_MAX_SECONDS,
        )

    @requires_bounded_hooks
    def test_our_default_wait_fits_inside_the_hosts_default_budget(self):
        self.assertLess(
            host.gate_budget_seconds(host.GATE_MAX_SECONDS),
            HOOK_TIMEOUTS._HOOK_CALLBACK_TIMEOUT_SECS,
        )

    @unittest.skipIf(BOUNDS_HOOKS, "this Hermes bounds plugin hooks")
    def test_an_unbounded_host_gets_the_whole_window(self):
        self.assertEqual(
            host.gate_budget_seconds(host.GATE_MAX_SECONDS), host.GATE_MAX_SECONDS
        )

    def test_the_directive_actions_we_return_are_still_honored(self):
        source = inspect.getsource(hermes_plugins._get_pre_tool_call_directive_details)
        self.assertIn('("block", "approve")', source)


@requires_hermes
class RegistrationContractTest(unittest.TestCase):
    def test_the_entry_point_group_we_publish_under_is_unchanged(self):
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        declared = pyproject.read_text(encoding="utf-8")
        self.assertIn(
            f'[project.entry-points."{hermes_plugins.ENTRY_POINTS_GROUP}"]', declared
        )

    def test_the_context_still_offers_every_registration_we_call(self):
        context = hermes_plugins.PluginContext
        for name in (
            "register_tool",
            "register_hook",
            "register_skill",
            "register_approval_transport",
            "register_system_prompt_section",
        ):
            self.assertTrue(callable(getattr(context, name, None)), name)

    def test_our_transport_name_is_one_hermes_accepts(self):
        self.assertNotEqual(host.TRANSPORT_NAME, "builtin")
        self.assertRegex(host.TRANSPORT_NAME, r"^[a-z0-9][a-z0-9_-]{0,63}$")

    def test_our_prompt_section_fits_the_position_and_size_hermes_allows(self):
        self.assertIn("after_memory", hermes_plugins.SYSTEM_PROMPT_SECTION_POSITIONS)
        self.assertLessEqual(
            len(plugin.SYSTEM_PROMPT_SECTION + plugin.QUESTION_ROUTING_PROMPT),
            hermes_plugins.MAX_SYSTEM_PROMPT_SECTION_CHARS,
        )

    def test_the_question_tool_we_redirect_is_hermes_own(self):
        import toolsets

        self.assertIn(plugin.HERMES_QUESTION_TOOL, toolsets.TOOLSETS[plugin.HERMES_QUESTION_TOOL]["tools"])

    def test_load_records_live_in_hermes_plugin_data(self):
        from hermes_constants import get_hermes_home

        plugin_data = Path(get_hermes_home()) / "plugin-data" / installation.PLUGIN_DATA_NAMESPACE
        self.assertEqual(installation.load_records_directory().parent, plugin_data)

    def test_we_declare_no_capability_we_would_have_to_be_granted(self):
        from hermes_cli.plugin_capabilities import VALID_CAPABILITY_IDS

        self.assertNotIn("tools.override", _registered_tool_overrides())
        self.assertTrue(VALID_CAPABILITY_IDS)


@requires_hermes
class ApprovalTransportContractTest(unittest.TestCase):
    def test_the_request_still_carries_everything_the_transport_reads(self):
        from hermes_cli.approval_transport import ApprovalRequest

        fields = set(ApprovalRequest.__dataclass_fields__)
        for name in (
            "command",
            "description",
            "pattern_key",
            "timeout_seconds",
            "allowed_choices",
        ):
            self.assertIn(name, fields)
        self.assertTrue(callable(ApprovalRequest.respond))

    def test_every_choice_we_offer_is_one_the_host_can_return(self):
        from hermes_cli.approval_transport import ApprovalRequest

        request = ApprovalRequest.create(
            command="rm -rf build",
            description="",
            pattern_key="destructive:rm",
            pattern_keys=("destructive:rm",),
            session_key="s",
            surface="cli",
            allow_session=True,
            allow_permanent=True,
        )
        offered = {choice for choice, _ in approval.CHOICE_LABELS}
        self.assertEqual(offered - set(request.allowed_choices), set())

    def test_a_transport_answer_is_correlated_the_way_we_build_it(self):
        from hermes_cli.approval_transport import ApprovalRequest

        request = ApprovalRequest.create(
            command="rm -rf build",
            description="",
            pattern_key="k",
            pattern_keys=("k",),
            session_key="s",
            surface="cli",
            allow_session=False,
            allow_permanent=False,
        )
        decision = request.respond("once")
        self.assertEqual(decision.request_id, request.request_id)
        self.assertEqual(decision.request_digest, request.digest)

    def test_the_config_keys_we_read_are_the_ones_the_host_reads(self):
        from tools.approval_context import _get_approval_transport_config

        config = {"security": {"approval": {"transport": "pushary", "transport_fallback": "builtin"}}}
        with mock.patch("hermes_cli.config.load_config_readonly", return_value=config):
            self.assertEqual(_get_approval_transport_config(), ("pushary", "builtin"))

    def test_outbound_detail_uses_the_hosts_strict_credential_redaction(self):
        from agent import redact

        vendor_key = "sk-" + "abcdefghij" * 30
        opaque = "opaque-test-value-0123456789"
        url = f"https://a.test/?token={opaque}"
        with mock.patch.object(redact, "_REDACT_ENABLED", False):
            for text, secret in ((vendor_key, vendor_key[:100]), (url, opaque), (f"Bearer {opaque}", opaque)):
                with self.subTest(text=text):
                    self.assertNotIn(secret, plugin._redact_outbound_text(text))
                    self.assertNotIn(secret, plugin._summarize_args({"url": text}))
                    self.assertNotIn(secret, plugin._arg_target({"url": text}))


def _registered_hooks():
    class HookRecorder:
        def __init__(self):
            self.hooks = []

        def register_tool(self, **kwargs):
            pass

        def register_hook(self, hook_name, callback):
            self.hooks.append(hook_name)

        def register_skill(self, *args, **kwargs):
            pass

        def register_approval_transport(self, *args, **kwargs):
            pass

        def register_system_prompt_section(self, *args, **kwargs):
            pass

    recorder = HookRecorder()
    plugin.register(recorder)
    return recorder.hooks


def _registered_tool_overrides():
    class OverrideRecorder:
        def __init__(self):
            self.overrides = set()

        def register_tool(self, override=False, **kwargs):
            if override:
                self.overrides.add("tools.override")

        def register_hook(self, *args, **kwargs):
            pass

        def register_skill(self, *args, **kwargs):
            pass

        def register_approval_transport(self, *args, **kwargs):
            pass

        def register_system_prompt_section(self, *args, **kwargs):
            pass

    recorder = OverrideRecorder()
    plugin.register(recorder)
    return recorder.overrides



def _present_through_hermes(present):
    from types import SimpleNamespace

    from tools import approval_context, approval_prompt

    calls = []
    manager = SimpleNamespace(get_approval_transport=lambda name: SimpleNamespace(present=present))
    with mock.patch.object(approval_context, "_get_approval_transport_config", return_value=(host.TRANSPORT_NAME, None)), \
            mock.patch.object(approval_context, "_get_approval_timeout", return_value=5), \
            mock.patch.object(approval_context, "_fire_approval_hook", side_effect=lambda name, **kw: calls.append((name, kw))), \
            mock.patch.object(approval_prompt, "get_plugin_manager", return_value=manager):
        approval_prompt._present_with_selected_transport(
            command="git push --force", description="", pattern_key="k", pattern_keys=["k"], session_key="s",
            surface="cli", allow_session=False, allow_permanent=False,
        )
    return [kwargs for name, kwargs in calls if name == "post_approval_response"]


@requires_hermes
class DesktopHalfContractTest(unittest.TestCase):
    def test_the_hook_that_ends_a_desktop_wait_is_one_the_host_fires(self):
        self.assertIn("post_approval_response", hermes_plugins.VALID_HOOKS)

    def test_the_host_names_our_transport_and_request_when_it_settles_one(self):
        responses = _present_through_hermes(lambda request: request.respond("once"))
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["surface"], plugin.PUSHARY_TRANSPORT_SURFACE)
        self.assertTrue(approval_ledger.is_request_id(responses[0]["request_id"]))
        self.assertEqual(responses[0]["choice"], "once")

    def test_a_failed_transport_settles_with_a_choice_the_ledger_accepts(self):
        def failing(request):
            raise approval.TransportUnavailable("handed back")

        choice = _present_through_hermes(failing)[0]["choice"]
        self.assertIn(choice, desktop_contract.HOST_FAILURE_OUTCOMES)
        self.assertTrue(approval_ledger.is_token(choice))

    def test_every_way_hermes_fails_a_transport_is_one_the_desktop_half_names(self):
        import time as clock

        from hermes_cli import approval_transport as transport

        def request():
            return transport.ApprovalRequest.create(
                command="git push --force", description="", pattern_key="k", pattern_keys=("k",), session_key="s",
                surface="cli", allow_session=True, allow_permanent=True, timeout_seconds=5,
            )

        stale = request()

        def run(present, timeout_seconds=2.0, is_interrupted=None):
            return transport.invoke_approval_transport(present, request(), timeout_seconds=timeout_seconds,
                                                       poll_interval=0.01, is_interrupted=is_interrupted).failure

        def raising(req):
            raise approval.TransportUnavailable("handed back")

        failures = {
            run(raising),
            run(lambda req: clock.sleep(0.5), timeout_seconds=0.05),
            run(lambda req: clock.sleep(0.5), is_interrupted=lambda: True),
            run(lambda req: "once"),
            run(lambda req: stale.respond("once")),
        }
        held = []
        while transport._transport_worker_slots.acquire(blocking=False):
            held.append(True)
        try:
            failures.add(run(lambda req: req.respond("once")))
        finally:
            for _ in held:
                transport._transport_worker_slots.release()
        self.assertEqual({f"transport_{failure}" for failure in failures}, set(desktop_contract.HOST_FAILURE_OUTCOMES))

    def test_the_event_the_desktop_half_listens_for_is_the_name_hermes_broadcasts(self):
        from hermes_cli.plugin_events import broadcast_plugin_event, plugin_event_name

        self.assertTrue(callable(broadcast_plugin_event))
        self.assertEqual(
            plugin_event_name(desktop_contract.PLUGIN_ID, desktop_contract.APPROVALS_CHANGED_EVENT),
            desktop_contract.APPROVALS_CHANGED_WIRE_EVENT,
        )

    def test_the_backend_serves_through_the_hosts_own_mount(self):
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except Exception as exc:
            self.skipTest(f"FastAPI is not importable here ({exc})")
        import json
        import sys
        import time

        from hermes_cli.web_server_dashboard import _dashboard_plugin_entry, _mount_one_plugin_api

        dashboard = Path(plugin.__file__).parent / "dashboard"
        entry = _dashboard_plugin_entry(json.loads((dashboard / "manifest.json").read_text()), desktop_contract.PLUGIN_ID,
                                        dashboard, "bundled")
        app = FastAPI()
        self.assertTrue(_mount_one_plugin_api(app, entry, {desktop_contract.PLUGIN_ID}, set()))
        backend_ledger = sys.modules["pushary_plugin_desktop_backend.approval_ledger"]
        backend_installation = sys.modules["pushary_plugin_desktop_backend.installation"]
        with tempfile.TemporaryDirectory(prefix="pushary-mount-") as directory, \
                mock.patch.object(backend_installation, "hermes_home", return_value=Path(directory)):
            now = int(time.time() * 1000)
            backend_ledger.open_approval(Path(directory), correlation_id="5a6b7c8d-9e0f-4a1b-8c2d-3e4f5a6b7c8d",
                                         request_id=None, subject="git push --force",
                                         choices=backend_ledger.offered_choices((("once", "Allow once"),)),
                                         pid=os.getpid(), opened_at_ms=now, deadline_at_ms=now + 60_000)
            response = TestClient(app).get(f"/api/plugins/{desktop_contract.PLUGIN_ID}{desktop_contract.APPROVALS_PATH}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["version"], desktop_contract.CONTRACT_VERSION)
        self.assertEqual(len(response.json()["waiting"]), 1)

    def test_the_backend_mounts_with_the_hosts_own_loader_rules(self):
        from hermes_cli.web_server_dashboard import _dashboard_plugin_entry
        import json

        dashboard = Path(plugin.__file__).parent / "dashboard"
        entry = _dashboard_plugin_entry(json.loads((dashboard / "manifest.json").read_text()), desktop_contract.PLUGIN_ID,
                                        dashboard, "user")
        self.assertTrue(entry["has_api"])
        self.assertTrue(entry["tab"].get("hidden"))
        self.assertTrue((dashboard / entry["entry"]).is_file())


@requires_hermes
class ContainerBackendContractTest(unittest.TestCase):
    def test_the_shell_tool_we_name_is_hermes_terminal_tool(self):
        from tools.terminal_tool import TERMINAL_SCHEMA

        self.assertEqual(TERMINAL_SCHEMA["name"], approval_coverage.HERMES_SHELL_TOOL)

    def test_the_built_in_backends_we_call_skipping_are_the_ones_hermes_skips(self):
        from tools import approval as hermes_approval

        for backend in ("local", "ssh", "modal", "daytona", "vercel_sandbox"):
            ours = approval_coverage.skips_dangerous_command_approvals({"TERMINAL_ENV": backend}, {})
            self.assertEqual(ours, hermes_approval._should_skip_container_guards(backend), backend)
        self.assertTrue(hermes_approval._should_skip_container_guards("docker", has_host_access=False))
        self.assertFalse(hermes_approval._should_skip_container_guards("docker", has_host_access=True))

    def test_we_read_host_access_the_way_hermes_does(self):
        from tools.terminal_tool import _docker_has_host_access, _docker_volume_uses_host_path

        for spec in ("/srv:/srv", "~/a:/a", "./a:/a", "../a:/a", "C:\\a:/a", "D:/a:/a", "cache:/cache", "", "  /x:/x"):
            self.assertEqual(approval_coverage.volume_binds_host_path(spec), _docker_volume_uses_host_path(spec), spec)
        mounted_volume = {"TERMINAL_ENV": "docker", "TERMINAL_DOCKER_VOLUMES": '["/srv:/srv"]'}
        self.assertFalse(approval_coverage.skips_dangerous_command_approvals(mounted_volume, {}))
        self.assertTrue(_docker_has_host_access({"env_type": "docker", "docker_volumes": ["/srv:/srv"]}))
        self.assertFalse(_docker_has_host_access({"env_type": "docker", "docker_volumes": []}))
        self.assertTrue(_docker_has_host_access({"env_type": "docker", "docker_mount_cwd_to_workspace": True,
                                                 "host_cwd": "/srv/app", "docker_volumes": []}))
        mounted_start_folder = {"TERMINAL_ENV": "docker", "TERMINAL_DOCKER_MOUNT_CWD_TO_WORKSPACE": "true"}
        self.assertFalse(approval_coverage.skips_dangerous_command_approvals(mounted_start_folder, {}))

    def test_the_environment_names_we_read_are_the_ones_hermes_bridges(self):
        from hermes_cli.config import TERMINAL_CONFIG_ENV_MAP

        self.assertEqual(TERMINAL_CONFIG_ENV_MAP["backend"], approval_coverage.TERMINAL_BACKEND_ENV)
        self.assertEqual(TERMINAL_CONFIG_ENV_MAP["docker_mount_cwd_to_workspace"], approval_coverage.DOCKER_MOUNT_CWD_ENV)
        self.assertEqual(TERMINAL_CONFIG_ENV_MAP["docker_volumes"], approval_coverage.DOCKER_VOLUMES_ENV)


if __name__ == "__main__":
    unittest.main()
