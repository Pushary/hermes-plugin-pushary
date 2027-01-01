import threading
from collections import OrderedDict

LOCAL_SURFACES = frozenset({"cli", "tui", "desktop", "local"})
RESULT_MAX_LENGTH = 200
NO_RESULT = "Session ended"
REMEMBERED_RESULT_LIMIT = 64

_results = OrderedDict()
_results_lock = threading.Lock()

REMEMBERED_SESSION_LIMIT = 256

_sessions_between_turns = OrderedDict()


def is_local_surface(platform):
    return str(platform or "").strip().lower() in LOCAL_SURFACES


def remember(turn_id, response):
    if not turn_id or not isinstance(response, str):
        return
    with _results_lock:
        _results[turn_id] = response
        while len(_results) > REMEMBERED_RESULT_LIMIT:
            _results.popitem(last=False)


def take(turn_id):
    with _results_lock:
        return _results.pop(turn_id, None)


def forget_turn_end(session_id):
    with _results_lock:
        _sessions_between_turns.pop(session_id, None)


def remember_turn_end(session_id):
    with _results_lock:
        _sessions_between_turns[session_id] = True
        while len(_sessions_between_turns) > REMEMBERED_SESSION_LIMIT:
            _sessions_between_turns.popitem(last=False)


def is_between_turns(session_id):
    with _results_lock:
        return session_id in _sessions_between_turns


def summary_of(response, redact):
    if not response or not response.strip():
        return None
    return " ".join(redact(response).split())[:RESULT_MAX_LENGTH] or None


def paused_action(running):
    return f"Paused with {running} background task{'' if running == 1 else 's'} still running"
