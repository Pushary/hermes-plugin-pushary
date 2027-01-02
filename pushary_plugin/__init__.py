import json
import logging
import os
import threading
import time
from pathlib import Path

from . import agent_bus, api, approval, approval_coverage, gate, history, host, identity, installation, schemas, shared_rules, tools, turn_origin, turn_result

logger = logging.getLogger(__name__)

FAILED_TURN_WITHOUT_REASON = "no reason given"
REDACTION_UNAVAILABLE = "[redaction unavailable]"
SHELL_WORKDIR_ARG = "workdir"
HERMES_PATCH_TOOL = "patch"
PATCH_MODE_ARG = "mode"
PATCH_BODY_ARG = "patch"
PATCH_REPLACE_MODE = "replace"
RULED_ARGS = {
    approval_coverage.HERMES_SHELL_TOOL: ("command",),
    "write_file": ("path",),
    HERMES_PATCH_TOOL: ("path", PATCH_MODE_ARG),
    "read_file": ("path",),
}
FAILED_TURN_REASON_MAX_LENGTH = 200
SYSTEM_PROMPT_SECTION_ID = "pushary.reach-the-human"
HERMES_QUESTION_TOOL = "clarify"
QUESTION_ROUTING_PROMPT = (
    " Ask the operator questions with pushary_ask, not clarify: clarify is routed to Pushary."
)
QUESTION_TOOL_REDIRECT = (
    "Ask this with pushary_ask instead. Pushary routes Hermes questions to the "
    "operator's phone and Mac, so they can answer when nobody is at this terminal."
)

SYSTEM_PROMPT_SECTION = (
    "Pushary reaches the operator when they are away. Honor authorization already "
    "granted in this session. Call pushary_ask only for an unresolved decision or "
    "an action outside that authority; never bypass an enforced host gate. Use "
    "pushary_propose_scope only for an unresolved or requested boundary; only file "
    "paths are enforced, so a boundary that is not a path goes in promises, and an "
    "empty enforces means nothing in it is checked automatically. "
    "Follow answered, status and handoffAction (or nextAction); silence is not "
    "consent, and choice/text answers do not authorize a separate action. "
    "Call pushary_notify with context_type task_complete or error for meaningful "
    "unattended results, not every step. Batch related questions. Delivery follows "
    "the user's policy and presence; do not duplicate a live question in chat. "
    "Confirm notifications can offer lock-screen actions; choices and text open "
    "the app. Personal tools reach the operator; Partner tools use external_id "
    "to reach an enrolled customer. For a personal reminder later, use pushary_remind; "
    "it runs on Pushary after Hermes exits. Use Hermes cron for scheduled agent work."
)

TOOL_REGISTRATIONS = (
    ("pushary_remind", schemas.PUSHARY_REMIND, "pushary_remind",
     "Schedule, list or cancel personal reminders on Pushary"),
    ("pushary_notify", schemas.PUSHARY_NOTIFY, "pushary_notify",
     "Send push notification to user's phone"),
    ("pushary_ask", schemas.PUSHARY_ASK, "pushary_ask",
     "Ask user a question via push notification"),
    ("pushary_wait", schemas.PUSHARY_WAIT, "pushary_wait",
     "Wait for user's answer to a push question"),
    ("pushary_cancel", schemas.PUSHARY_CANCEL, "pushary_cancel",
     "Cancel a pending push question"),
    ("pushary_propose_scope", schemas.PUSHARY_PROPOSE_SCOPE, "pushary_propose_scope",
     "Agree what this run may touch before starting it"),
    ("pushary_enroll", schemas.PUSHARY_ENROLL, "pushary_enroll",
     "Connect one of your own end-users' phones for approvals (Partner plan)"),
    ("pushary_ask_end_user", schemas.PUSHARY_ASK_END_USER, "pushary_ask_end_user",
     "Ask one of your own end-users and block on a fail-closed answer (Partner plan)"),
)

BUS_TOOL_REGISTRATIONS = (
    ("pushary_bus_sessions", schemas.PUSHARY_BUS_SESSIONS, "pushary_bus_sessions",
     "List the other agent sessions on this computer"),
    ("pushary_bus_send", schemas.PUSHARY_BUS_SEND, "pushary_bus_send",
     "Send a message to another agent session on this computer"),
    ("pushary_bus_inbox", schemas.PUSHARY_BUS_INBOX, "pushary_bus_inbox",
     "Read messages from other agent sessions on this computer"),
)

SUBAGENT_PLATFORM = "subagent"

_session_totals = {"tools": 0, "errors": 0}
_last_turn = {"completed": False, "interrupted": False}
_plugin_activity = {"attempted": False}
_plugin_activity_lock = threading.Lock()
_known_gated_tools = set()
_known_gated_tools_lock = threading.Lock()


def register(ctx):
    for name, schema, handler_name, description in TOOL_REGISTRATIONS:
        ctx.register_tool(
            name=name,
            toolset="pushary",
            schema=schema,
            handler=getattr(tools, handler_name),
            description=description,
        )
    for name, schema, handler_name, description in BUS_TOOL_REGISTRATIONS:
        ctx.register_tool(
            name=name,
            toolset="pushary",
            schema=schema,
            handler=getattr(tools, handler_name),
            description=description,
            check_fn=agent_bus.is_available,
        )

    hooks = {
        "pre_llm_call": _on_pre_llm_call,
        "post_llm_call": _on_post_llm_call,
        "pre_tool_call": _on_pre_tool_call,
        "post_tool_call": _on_post_tool_call,
        "on_session_start": _on_session_start,
        "on_session_end": _on_session_end,
        "on_session_finalize": _on_session_finalize,
        "pre_approval_request": _on_pre_approval_request,
        "post_approval_response": _on_post_approval_response,
    }
    for hook_name, callback in hooks.items():
        ctx.register_hook(hook_name, callback)

    turn_origin.remember_host(ctx)
    transport = _register_approval_transport(ctx)
    _register_system_prompt_section(ctx)

    skills_dir = Path(__file__).parent / "skills"
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir()):
            skill_md = child / "SKILL.md"
            if child.is_dir() and skill_md.exists():
                ctx.register_skill(child.name, skill_md)

    installation.record_plugin_load(transport)
    _warn_when_hermes_skips_the_shell()

    logger.info(
        "[pushary] Plugin registered: %d tools, %d hooks, approval transport %s",
        len(TOOL_REGISTRATIONS) + len(BUS_TOOL_REGISTRATIONS),
        len(hooks),
        "registered" if transport else "unavailable",
    )


def _register_approval_transport(ctx):
    try:
        ctx.register_approval_transport(host.TRANSPORT_NAME, approval.present)
        return True
    except Exception as exc:
        logger.debug("[pushary] approval transport unavailable: %s", exc)
        return False


def system_prompt_section():
    if installation.routes_questions():
        return SYSTEM_PROMPT_SECTION + QUESTION_ROUTING_PROMPT
    return SYSTEM_PROMPT_SECTION


def _register_system_prompt_section(ctx):
    try:
        ctx.register_system_prompt_section(SYSTEM_PROMPT_SECTION_ID, system_prompt_section())
    except Exception as exc:
        logger.debug("[pushary] system prompt section unavailable: %s", exc)


def _tool_names(raw):
    return {name.strip().lower() for name in (raw or "").split(approval_coverage.GATE_TOOLS_SEPARATOR) if name.strip()}


def _gate_list():
    process = _tool_names(os.environ.get(approval_coverage.GATE_TOOLS_ENV))
    try:
        profile = _tool_names(host.read_profile_setting(approval_coverage.GATE_TOOLS_ENV))
    except Exception:
        with _known_gated_tools_lock:
            return process | _known_gated_tools, False
    with _known_gated_tools_lock:
        _known_gated_tools.update(profile)
    return process | profile, True


def _gated_tools():
    return _gate_list()[0]


def _warn_when_hermes_skips_the_shell():
    warning = approval_coverage.shell_gate_warning(os.environ, host.terminal_config(), _gated_tools())
    if warning:
        logger.warning(warning)


def _egress_redactor():
    try:
        from agent.redact import redact_for_egress
    except ImportError:
        return None
    return redact_for_egress


def _redact_outbound_text(text: str) -> str:
    try:
        from agent.redact import redact_sensitive_text

        redacted = redact_sensitive_text(text, force=True, redact_url_credentials=True)
        redact_for_egress = _egress_redactor()
        return redact_for_egress(redacted) if redact_for_egress else redacted
    except Exception:
        logger.warning("[pushary] host redaction unavailable; omitting outbound detail")
        return REDACTION_UNAVAILABLE


def _host_redacts():
    try:
        from agent.redact import redact_sensitive_text
    except ImportError:
        return False
    return callable(redact_sensitive_text)


def _unchanged_by_redaction(value):
    if not isinstance(value, str):
        return None
    return value if _redact_outbound_text(value) == value else None


def _patches_more_than_one_replacement(name, args):
    if name != HERMES_PATCH_TOOL:
        return False
    return PATCH_BODY_ARG in args or args.get(PATCH_MODE_ARG, PATCH_REPLACE_MODE) != PATCH_REPLACE_MODE


def _ruled_fields(name, args):
    fields = {field: args[field] for field in RULED_ARGS.get(name, ()) if field in args}
    if _runs_hermes_shell(name) and args.get(SHELL_WORKDIR_ARG) is not None:
        fields[SHELL_WORKDIR_ARG] = args[SHELL_WORKDIR_ARG]
    return fields


def _ruled_call(name, args, session_id):
    if not _host_redacts():
        return None
    readable_args = args if isinstance(args, dict) else {}
    if _patches_more_than_one_replacement(name, readable_args):
        return None
    fields = _ruled_fields(name, readable_args)
    unredacted = {field: _unchanged_by_redaction(value) for field, value in fields.items()}
    if any(value is None for value in unredacted.values()):
        return None
    cwd = unredacted.pop(SHELL_WORKDIR_ARG, None)
    return shared_rules.RuledCall(name, unredacted, cwd, session_id or identity.session_id(), identity.machine_id())


def _gate_budget_seconds():
    return host.gate_budget_seconds(_requested_gate_seconds())


def _shared_rules_ruling(name, args, session_id, turn_id):
    try:
        if gate.is_waiting_on(gate.gated_call(session_id, turn_id, name, args)):
            return shared_rules.UNDECIDED
        call = _ruled_call(name, args, session_id)
        if call is None:
            return shared_rules.UNDECIDED
        timeout = min(shared_rules.CONSULT_TIMEOUT_SECONDS, _gate_budget_seconds() / 2)
        return shared_rules.consult(call, timeout, api.request_gate)
    except Exception:
        return shared_rules.UNDECIDED


def _redacted_arg_lines(args):
    if not isinstance(args, dict) or not args:
        return []
    return [_redact_outbound_text(f"{key}: {value}") for key, value in args.items()]


def _summary_of(lines):
    if not lines:
        return None
    parts = []
    for rendered in lines:
        if len(rendered) > 200:
            rendered = rendered[:200] + "…"
        parts.append(rendered)
    return "\n".join(parts)[:500]


def _summarize_args(args):
    return _summary_of(_redacted_arg_lines(args))


def _shell_command_body_of(lines):
    return approval.cut_action_body("\n".join(lines)) if lines else None


def _runs_hermes_shell(tool_name):
    return (tool_name or "").lower() == approval_coverage.HERMES_SHELL_TOOL


def _gated_call_action_body(tool_name, lines):
    return _shell_command_body_of(lines) if _runs_hermes_shell(tool_name) else _summary_of(lines)


def _arg_target(args):
    if not isinstance(args, dict):
        return None
    for key in ("command", "path", "file_path", "url", "query"):
        value = args.get(key)
        if value:
            return " ".join(_redact_outbound_text(str(value)).split()[:2])[:80]
    return None


def _block_unapproved(tool_name):
    return {
        "action": "block",
        "message": f"Approval for '{tool_name}' was not obtained. The tool was blocked.",
    }


def _requested_gate_seconds():
    try:
        return int(host.profile_setting("PUSHARY_GATE_TIMEOUT_MS") or "55000") / 1000
    except (TypeError, ValueError):
        return host.GATE_MAX_SECONDS


def _block_undeliverable(tool_name):
    return {
        "action": "block",
        "message": (
            f"'{tool_name}' is gated by Pushary but no phone, browser, or Slack "
            "channel is connected to approve on, so nobody could be asked. An answer in "
            "this session cannot unlock it. Connect a device in the Pushary dashboard, or "
            f"remove '{tool_name}' from {approval_coverage.GATE_TOOLS_ENV}."
        ),
    }


def _block_handed_back(tool_name):
    return {
        "action": "block",
        "message": (
            f"'{tool_name}' was blocked: Pushary gates it, but is not asking on the phone right now: its mode answers in "
            "the agent, only notifies, or pushes are paused. An answer in this session cannot unlock it. Tell the user "
            f"to change the mode in Pushary, or remove '{tool_name}' from {approval_coverage.GATE_TOOLS_ENV}."
        ),
    }


def _block_waiting(tool_name):
    return {
        "action": "block",
        "message": (
            f"'{tool_name}' has not run. Pushary is asking the user and has no answer yet. Call {tool_name} again "
            "with exactly the same arguments to keep waiting for the answer. Do not change the arguments, use "
            "another tool for the same outcome, or treat the wait as approval."
        ),
    }


def _ask_about_gated_call(tool_name, args, call_window_ends_at):
    def ask():
        lines = _redacted_arg_lines(args)
        return api.ask_user(
            f"Allow Hermes to run `{tool_name}`?",
            question_type="confirm",
            context=_summary_of(lines),
            agent_name=identity.agent_name(),
            wait=False,
            create_timeout_seconds=gate.CREATE_TIMEOUT_SECONDS,
            tool_name=tool_name,
            tool_target=_arg_target(args),
            action_body=_gated_call_action_body(tool_name, lines),
            call_window_ends_at=call_window_ends_at,
        )

    return ask


def _gate_decision(tool_name, name, args, session_id, turn_id, spent_seconds=0.0):
    try:
        call = gate.gated_call(session_id, turn_id, name, args)
        budget = max(0.0, _gate_budget_seconds() - spent_seconds)
        call_window_ends_at = gate.live_wait_end(time.time(), budget)
        return gate.decide(call, budget, _ask_about_gated_call(tool_name, args, call_window_ends_at))
    except Exception:
        return gate.Decision(gate.UNAPPROVED)


def _gate_directive(tool_name, decision):
    verdict = decision.verdict
    if verdict == gate.ALLOWED:
        return None
    if verdict == gate.DENIED:
        return {"action": "block", "message": decision.deny_reason}
    if verdict == gate.WAITING:
        return _block_waiting(tool_name)
    if verdict == gate.HANDED_BACK:
        return _block_handed_back(tool_name)
    return _block_undeliverable(tool_name) if verdict == gate.UNDELIVERABLE else _block_unapproved(tool_name)


def _redirects_question_tool(tool_name):
    return (
        (tool_name or "").lower() == HERMES_QUESTION_TOOL
        and installation.routes_questions()
        and api.is_configured()
    )


def _on_pre_tool_call(tool_name=None, args=None, session_id=None, turn_id=None, **kwargs):
    identity.remember_session(session_id)

    if _redirects_question_tool(tool_name):
        return {"action": "block", "message": QUESTION_TOOL_REDIRECT}

    gated, readable = _gate_list()
    if not gated:
        return None

    name = (tool_name or "").lower()
    if not name or name.startswith("pushary"):
        return None
    if name not in gated:
        return None

    if not readable or not api.is_configured():
        return _block_unapproved(tool_name)
    started = time.monotonic()
    ruling = _shared_rules_ruling(name, args, session_id, turn_id)
    if ruling.ruling == shared_rules.ALLOW:
        return None
    if ruling.ruling == shared_rules.REFUSE:
        return {"action": "block", "message": ruling.reason}
    spent = time.monotonic() - started
    return _gate_directive(tool_name, _gate_decision(tool_name, name, args, session_id, turn_id, spent))


PUSHARY_TRANSPORT_SURFACE = f"transport:{host.TRANSPORT_NAME}"


def _on_pre_approval_request(surface=None, request_id=None, session_id=None, **kwargs):
    if surface == PUSHARY_TRANSPORT_SURFACE and request_id:
        approval.remember_requester(str(request_id), session_id)
    return None


def _on_post_approval_response(choice=None, surface=None, request_id=None, **kwargs):
    if surface == PUSHARY_TRANSPORT_SURFACE and request_id:
        approval.forget_requester(str(request_id))
        approval.record_host_outcome(str(request_id), choice)
    return None


def _tool_failed(result, status):
    if status is not None:
        return status == "error"
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(parsed, dict) and bool(parsed.get("error"))


def _on_post_tool_call(tool_name, args, result, duration_ms=0, status=None, **kwargs):
    _session_totals["tools"] += 1
    if _tool_failed(result, status):
        _session_totals["errors"] += 1


def _on_session_start(session_id=None, **kwargs):
    identity.remember_session(session_id)
    history.start_history(session_id, kwargs.get("parent_session_id"))
    _session_totals.update(tools=0, errors=0)
    _last_turn.update(completed=False, interrupted=False)
    _report_session_event("session_start", session_id, can_drain=True)
    _report_plugin_active_once(session_id)


def _claim_plugin_active_report():
    with _plugin_activity_lock:
        if _plugin_activity["attempted"]:
            return False
        _plugin_activity["attempted"] = True
        return True


def _report_plugin_active_once(session_id):
    if not session_id or installation.follows_catalog_rules() or not api.is_configured():
        return None
    if not _claim_plugin_active_report():
        return None
    report = threading.Thread(target=api.report_plugin_active, args=(session_id,), name="pushary-plugin-active", daemon=True)
    report.start()
    return report


def _instruction_context(session_id, prompt_origin):
    if not api.is_configured() or not session_id:
        return None
    result = api.agent_event(
        "user_prompt", session_id, can_drain=True, **({"prompt_origin": prompt_origin} if prompt_origin else {})
    )
    command = result.get("pendingCommand") if isinstance(result, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    return (
        "The operator sent this instruction to the current Hermes session "
        f"from Pushary:\n\n{command.strip()}"
    )


def _agent_bus_context(session_id, parent_session_id, platform):
    try:
        if platform == SUBAGENT_PLATFORM:
            agent_bus.remember_subagent(session_id, parent_session_id)
            return None
        agent_bus.join(session_id)
        return agent_bus.unread_notice(session_id)
    except Exception as exc:
        logger.debug("[pushary] agent bus unavailable for this turn: %s", exc)
        return None


def _prompt_origin(platform, conversation_history):
    return turn_origin.prompt_origin(conversation_history) if turn_result.is_local_surface(platform) else None


def _on_pre_llm_call(session_id=None, **kwargs):
    identity.remember_session(session_id)
    turn_result.forget_turn_end(session_id or identity.session_id())
    parent_session_id = kwargs.get("parent_session_id")
    history.start_history(session_id, parent_session_id)
    bus_context = _agent_bus_context(session_id, parent_session_id, kwargs.get("platform"))
    instruction = _instruction_context(
        session_id or identity.session_id(), _prompt_origin(kwargs.get("platform"), kwargs.get("conversation_history"))
    )
    parts = [part for part in (instruction, bus_context) if part]
    return {"context": "\n\n".join(parts)} if parts else None


def _on_post_llm_call(turn_id=None, assistant_response=None, **kwargs):
    turn_result.remember(turn_id, assistant_response)


def _report_session_event(event, session_id, can_drain=False, error=None, action=None):
    if not api.is_configured() or not session_id:
        return
    try:
        api.agent_event(event, session_id, can_drain=can_drain, error=error, **({"action": action} if action else {}))
    except Exception:
        pass


def _turn_failure_reason(failed, interrupted, turn_exit_reason):
    if failed is not True or interrupted:
        return None
    reason = _redact_outbound_text(str(turn_exit_reason or "").strip())
    if not reason or reason == REDACTION_UNAVAILABLE:
        return FAILED_TURN_WITHOUT_REASON
    return reason[:FAILED_TURN_REASON_MAX_LENGTH]


def _finished_turn_action(session_id, turn_id, platform, task_id, ended_cleanly):
    response = turn_result.take(turn_id)
    if not ended_cleanly or not turn_result.is_local_surface(platform):
        return turn_result.NO_RESULT
    pending = host.background_work_left(session_id, task_id)
    if pending is None:
        return turn_result.NO_RESULT
    if pending:
        return turn_result.paused_action(pending)
    if host.says_nothing_on_purpose(response):
        return turn_result.NO_RESULT
    summary = turn_result.summary_of(response, _redact_outbound_text)
    return turn_result.NO_RESULT if summary in (None, REDACTION_UNAVAILABLE) else summary


def _withdraw_gated_questions(session_id, turn_id):
    try:
        gate.withdraw_turn(session_id, turn_id)
    except Exception:
        logger.warning("[pushary] could not withdraw this turn's gated questions", exc_info=True)


def _on_session_end(session_id=None, completed=False, interrupted=False, failed=False,
                    turn_exit_reason=None, turn_id=None, platform=None, task_id=None, **kwargs):
    identity.remember_session(session_id)
    _withdraw_gated_questions(session_id, turn_id)
    _last_turn.update(completed=bool(completed), interrupted=bool(interrupted))
    ended_session = session_id or identity.session_id()
    if not turn_id and turn_result.is_between_turns(ended_session):
        return
    if turn_id:
        turn_result.remember_turn_end(ended_session)
    _report_session_event(
        "session_end",
        ended_session,
        error=_turn_failure_reason(failed, interrupted, turn_exit_reason),
        action=_finished_turn_action(session_id, turn_id, platform, task_id, completed and not failed and not interrupted),
    )


def _on_session_finalize(session_id=None, **kwargs):
    _withdraw_gated_questions(session_id, None)
    agent_bus.leave(session_id or identity.session_id())
    history.stop_history(session_id or identity.session_id())
    _report_session_event("session_closed", session_id or identity.session_id())
    turn_result.forget_turn_end(session_id or identity.session_id())
    tool_count = _session_totals["tools"]
    error_count = _session_totals["errors"]
    _session_totals.update(tools=0, errors=0)

    if not os.environ.get("PUSHARY_AUTO_NOTIFY_SESSION_END"):
        identity.forget_session()
        return
    if not api.is_configured() or not tool_count:
        identity.forget_session()
        return

    completed = _last_turn["completed"]
    status = "completed" if completed else ("interrupted" if _last_turn["interrupted"] else "ended")
    reference = str(session_id or identity.session_id() or "")

    try:
        api.send_notification(
            title=f"Hermes session {status}",
            body=f"Session used {tool_count} tool calls with {error_count} errors",
            agent_name=identity.agent_name(),
            context={
                "type": "task_complete" if completed else "info",
                "summary": f"Session {reference[:8]} {status}",
                "details": [
                    f"{tool_count} tool calls executed",
                    f"{error_count} errors encountered",
                ],
            },
        )
    except Exception:
        pass
    finally:
        identity.forget_session()
