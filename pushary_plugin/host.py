import importlib
import os

TRANSPORT_NAME = "pushary"

HOOK_TIMEOUT_DEFAULT_SECONDS = 30.0
HOOK_TIMEOUT_MAX_SECONDS = 600.0

GATE_HEADROOM_SECONDS = 5.0
GATE_MAX_SECONDS = 55.0

# The last Hermes that runs a pre_tool_call callback to completion. Anything
# after this abandons one that outlives plugins.hook_callback_timeout.
UNBOUNDED_THROUGH_VERSION = (0, 20, 5)
UNSTAMPED_VERSION = (0, 0, 0)


def _config():
    try:
        from hermes_cli.config import load_config_readonly

        loaded = load_config_readonly()
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _section(node, *path):
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
        if node is None:
            return {}
    return node if isinstance(node, dict) else {}


def profile_secret(name):
    try:
        from agent.secret_scope import get_secret
    except Exception:
        return os.environ.get(name) or None
    try:
        return get_secret(name) or None
    except Exception:
        return None


def read_profile_setting(name):
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return os.environ.get(name) or None
    return get_secret(name) or None


def profile_setting(name):
    try:
        return read_profile_setting(name)
    except Exception:
        return os.environ.get(name) or None


def hermes_version_label():
    try:
        from importlib.metadata import version

        return version("hermes-cli")
    except Exception:
        try:
            import hermes_cli

            label = getattr(hermes_cli, "__version__", None)
        except Exception:
            return None
    return str(label) if label else None


def _hermes_version():
    """This Hermes as a comparable tuple, or None when it will not say."""
    raw = hermes_version_label()
    if not raw:
        return None
    parts = []
    for piece in str(raw).split(".")[:3]:
        digits = ""
        for char in piece:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            return None
        parts.append(int(digits))
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def bounds_pre_tool_call():
    """Whether this Hermes abandons a slow pre_tool_call callback.

    The timeout was added after 0.20.5, which runs plugin hooks to completion.
    Clamping the wait on a host that would never have cut it off just shortens
    the window the user has to answer, for nothing.

    Unreadable means assume bounded. A wait that is shorter than it had to be
    costs the user seconds; a wait longer than the host allows costs them the
    answer they already gave.

    That rule is why the private symbol is not asked on its own. `hasattr` on
    `_HOOK_TIMEOUT_FAIL_CLOSED_HOOKS` cannot tell "this host runs hooks to
    completion" apart from "the private name moved", and those two answers want
    opposite behaviour: the first earns the full window, the second spends 55
    seconds against a budget of 30 and loses an answer the user already gave.
    A rename is the likelier of the two, because a private name is the one thing
    a host is free to change. So the symbol is taken as proof of bounded, and
    only a version this side of the timeout landing is taken as proof of the
    other. Anything unreadable falls to bounded.
    """
    try:
        from hermes_cli import plugins
    except Exception:
        return True
    if hasattr(plugins, "_HOOK_TIMEOUT_FAIL_CLOSED_HOOKS"):
        return True
    version = _hermes_version()
    if version is None or version == UNSTAMPED_VERSION:
        return True
    return version > UNBOUNDED_THROUGH_VERSION


def hook_callback_timeout_seconds():
    raw = _section(_config(), "plugins").get("hook_callback_timeout")
    if raw is None:
        return HOOK_TIMEOUT_DEFAULT_SECONDS
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        return HOOK_TIMEOUT_DEFAULT_SECONDS
    if timeout < 0:
        return HOOK_TIMEOUT_DEFAULT_SECONDS
    return min(timeout, HOOK_TIMEOUT_MAX_SECONDS)


def gate_budget_seconds(requested_seconds):
    if not bounds_pre_tool_call():
        return max(1.0, min(float(requested_seconds), GATE_MAX_SECONDS))
    timeout = hook_callback_timeout_seconds()
    if timeout <= 0:
        return max(1.0, min(float(requested_seconds), GATE_MAX_SECONDS))
    headroom = min(GATE_HEADROOM_SECONDS, timeout / 2)
    return min(max(1.0, float(requested_seconds)), timeout - headroom, GATE_MAX_SECONDS)


def terminal_config():
    return _section(_config(), "terminal")


def pushary_is_selected_transport():
    selected = _section(_config(), "security", "approval").get("transport")
    return str(selected or "").strip().lower() == TRANSPORT_NAME


DELEGATION_MODULES = ("agent.subagents.background", "tools.async_delegation")
PROCESS_NOTICE_MODULES = (
    ("agent.completion_notices.awaiting", "terminal_backends.process_registry"),
    ("tools.process_registry_awaiting", "tools.process_registry"),
)


def _first_importable(names):
    for name in names:
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    return None


def _delegations_left(session_id):
    return 1 if _first_importable(DELEGATION_MODULES).has_live_for_session(parent_session_id=session_id) else 0


def _processes_left(task_id):
    for awaiting_name, registry_name in PROCESS_NOTICE_MODULES:
        awaiting, registry = _first_importable((awaiting_name,)), _first_importable((registry_name,))
        if awaiting and registry:
            return 1 if awaiting.awaits_notification(registry.process_registry, [task_id]) else 0
    raise LookupError("this Hermes does not say which background processes report back")


def background_work_left(session_id, task_id):
    try:
        return _delegations_left(session_id) + _processes_left(task_id)
    except Exception:
        return None


def says_nothing_on_purpose(response):
    try:
        from gateway.response_filters import is_intentional_silence_response

        return is_intentional_silence_response(response)
    except Exception:
        return False
