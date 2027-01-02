BACKGROUND_WORK = "background_work"
BACKGROUND_PRODUCERS = frozenset({"process_notification", "delegation_result"})
BACKGROUND_MESSAGE_LABELS = frozenset({"process_complete", "async_delegation_complete"})

_host_turn_origin = None


def remember_host(ctx):
    global _host_turn_origin
    reader = getattr(ctx, "turn_origin", None)
    _host_turn_origin = reader if callable(reader) else None


def _named_by_the_host():
    if _host_turn_origin is None:
        return False
    try:
        return _host_turn_origin() in BACKGROUND_PRODUCERS
    except Exception:
        return False


def _labelled_in_the_conversation(conversation_history):
    if not isinstance(conversation_history, list) or not conversation_history:
        return False
    newest = conversation_history[-1]
    if not isinstance(newest, dict) or newest.get("role") != "user":
        return False
    label = newest.get("display_kind")
    return isinstance(label, str) and label in BACKGROUND_MESSAGE_LABELS


def prompt_origin(conversation_history):
    if _named_by_the_host() or _labelled_in_the_conversation(conversation_history):
        return BACKGROUND_WORK
    return None
