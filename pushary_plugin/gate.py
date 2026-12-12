from __future__ import annotations

import contextvars
import hashlib
import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable, Deque, List, Literal, Mapping, NamedTuple, Optional

from . import api, cancellation, identity, installation

ANSWER_WINDOW_SECONDS = 600.0
CREATE_TIMEOUT_SECONDS = 30.0
REQUEST_GRACE_SECONDS = 2.0
MIN_POLL_SECONDS = 1.0
POLL_PAUSE_SECONDS = 1.0
LATE_ANSWER_POLL_MS = 1000
APPROVAL_REUSE_SECONDS = 5.0
ENDED_TURN_LIMIT = 256
WAIT_FOR_ANSWER = "wait_for_answer"
DENY_ANSWER = "no"
APPROVE_ANSWER = "yes"
PHONE_DENIAL_PREFIX = "Denied from your phone: "
USER_DENIED_REASON = "The user denied this in Pushary. Do not retry it or work around it; ask the user what to do instead."
TEAMMATE_DENIAL_PREFIX = "Denied by a teammate: "
TEAMMATE_DENIED_REASON = "A teammate denied this in Pushary. Do not retry it or work around it; ask the user what to do instead."
SLACK_DENIAL_PREFIX = "Denied in Slack: "
SLACK_DENIED_REASON = "Someone denied this in Slack. Do not retry it or work around it; ask the user what to do instead."
DENIER_THE_USER = "the_user"
DENIER_A_TEAMMATE = "a_teammate"
DENIER_SLACK = "slack"
DENIAL_WORDING: Mapping[str, tuple[str, str]] = {
    DENIER_THE_USER: (PHONE_DENIAL_PREFIX, USER_DENIED_REASON),
    DENIER_A_TEAMMATE: (TEAMMATE_DENIAL_PREFIX, TEAMMATE_DENIED_REASON),
    DENIER_SLACK: (SLACK_DENIAL_PREFIX, SLACK_DENIED_REASON),
}

Verdict = Literal["allowed", "denied", "undeliverable", "handed_back", "waiting", "unapproved"]
ALLOWED: Verdict = "allowed"
DENIED: Verdict = "denied"
UNDELIVERABLE: Verdict = "undeliverable"
HANDED_BACK: Verdict = "handed_back"
WAITING: Verdict = "waiting"
UNAPPROVED: Verdict = "unapproved"

Answer = Mapping[str, object]
Ask = Callable[[], Answer]


class Decision(NamedTuple):
    verdict: Verdict
    deny_reason: str = ""


class GatedCall(NamedTuple):
    home: str
    session_id: str
    turn_id: str
    tool_name: str
    arguments: str


class Turn(NamedTuple):
    home: str
    session_id: str
    turn_id: str


class Question:
    def __init__(self, call: GatedCall) -> None:
        self.call = call
        self.opened_monotonic = time.monotonic()
        self.opened_wall = time.time()
        self.correlation_id = ""
        self.claimed = True
        self.claimed_at = self.opened_monotonic
        self.read_monotonic = self.opened_monotonic
        self.read_wall = self.opened_wall
        self.outcome: Optional[Verdict] = None
        self.deny_reason = USER_DENIED_REASON
        self.withdrawn = threading.Event()
        self.step_finished = threading.Event()
        self.step_finished.set()

    def has_expired(self) -> bool:
        return _seconds_since(self.opened_monotonic, self.opened_wall) >= ANSWER_WINDOW_SECONDS

    def note_read_started(self) -> None:
        self.read_monotonic = time.monotonic()
        self.read_wall = time.time()

    def approval_must_be_read_again(self) -> bool:
        read_by_an_earlier_call = self.read_monotonic < self.claimed_at
        return read_by_an_earlier_call and _seconds_since(self.read_monotonic, self.read_wall) > APPROVAL_REUSE_SECONDS

    def usable_outcome(self) -> Optional[Verdict]:
        outcome = self.outcome
        return None if outcome == ALLOWED and self.approval_must_be_read_again() else outcome


def live_wait_end(now_wall: float, live_wait_seconds: float) -> str:
    ends = datetime.fromtimestamp(now_wall + max(0.0, live_wait_seconds), timezone.utc)
    return f"{ends.strftime('%Y-%m-%dT%H:%M:%S')}.{ends.microsecond // 1000:03d}Z"


def _seconds_since(monotonic: float, wall: float) -> float:
    return max(time.monotonic() - monotonic, time.time() - wall)


_questions: List[Question] = []
_ended_turns: Deque[Turn] = deque(maxlen=ENDED_TURN_LIMIT)
_lock = threading.Lock()


def gated_call(session_id: Optional[str], turn_id: Optional[str], tool_name: str, args: object) -> GatedCall:
    encoded = json.dumps(args, sort_keys=True, ensure_ascii=True, default=repr)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return GatedCall(str(installation.hermes_home()), str(session_id or ""), str(turn_id or ""), tool_name, digest)


def is_same_call(asked: GatedCall, retried: GatedCall) -> bool:
    if (asked.home, asked.tool_name, asked.arguments) != (retried.home, retried.tool_name, retried.arguments):
        return False
    if asked.session_id != retried.session_id:
        return False
    if asked.turn_id or retried.turn_id:
        return asked.turn_id == retried.turn_id
    return bool(asked.session_id)


def belongs_to_turn(call: GatedCall, home: str, session_id: str, turn_id: str) -> bool:
    if call.home != home or (session_id and call.session_id != session_id):
        return False
    if turn_id and call.turn_id:
        return call.turn_id == turn_id
    return bool(session_id) and call.session_id == session_id


def can_be_retried(call: GatedCall) -> bool:
    return bool(call.turn_id or call.session_id)


def _may_still_be_answered(answer: Answer) -> bool:
    if answer.get("error"):
        return True
    return answer.get("nextAction") == WAIT_FOR_ANSWER and not answer.get("handoffAction")


def _could_not_be_read(answer: Answer) -> bool:
    return not answer.get("answered") and answer.get("status") == cancellation.UNAVAILABLE_STATUS


def _denial_wording_for(denier: object) -> tuple[str, str]:
    users_wording = DENIAL_WORDING[DENIER_THE_USER]
    return DENIAL_WORDING.get(denier, users_wording) if isinstance(denier, str) else users_wording


def deny_reason_from(value: object, note: object = None, denier: object = None) -> str:
    prefix, plain_reason = _denial_wording_for(denier)
    typed_note = note.strip() if isinstance(note, str) else ""
    if typed_note:
        return f"{prefix}{typed_note}"
    if isinstance(value, str) and value and value not in (DENY_ANSWER, APPROVE_ANSWER):
        return f"{prefix}{value}"
    return plain_reason


def _answered_verdict(question: Question, answer: Answer) -> Verdict:
    if api.is_affirmative(answer.get("value")):
        return ALLOWED
    question.deny_reason = deny_reason_from(answer.get("value"), answer.get("note"), answer.get("denier"))
    return DENIED


def _hand_back_verdict(answer: Answer) -> Verdict:
    if answer.get("noDevices"):
        return UNDELIVERABLE
    return HANDED_BACK if answer.get("handoffAction") else UNAPPROVED


def _withdraw_unless_answered(question: Question, hand_back: Verdict) -> Verdict:
    correlation_id = question.correlation_id
    result = cancellation.classify_cancellation(api.cancel_question(correlation_id))
    if result in (cancellation.WITHDRAWN_BY_THIS_CALL, cancellation.CANCELLED_UNPROVEN):
        return hand_back
    if result != cancellation.NOT_PENDING:
        return UNAPPROVED
    late = api.wait_for_answer(correlation_id, LATE_ANSWER_POLL_MS)
    return _answered_verdict(question, late) if late.get("answered") else UNAPPROVED


def _outcome_of(question: Question, answer: Answer) -> Optional[Verdict]:
    if answer.get("answered"):
        return _answered_verdict(question, answer)
    if _may_still_be_answered(answer):
        return None
    if answer.get("handoffAction") == cancellation.STOP_HANDOFF:
        return UNAPPROVED
    return _withdraw_unless_answered(question, _hand_back_verdict(answer))


def _cancel_quietly(correlation_ids: List[str]) -> None:
    for correlation_id in correlation_ids:
        try:
            api.cancel_question(correlation_id)
        except Exception:
            continue


def _in_background(name: str, target: Callable[..., None], *args: object) -> threading.Thread:
    worker = threading.Thread(target=contextvars.copy_context().run, args=(target, *args), name=name, daemon=True)
    worker.start()
    return worker


def _withdraw(should_withdraw: Callable[[Question], bool], ended: Optional[Turn] = None) -> Optional[threading.Thread]:
    with _lock:
        if ended is not None:
            _ended_turns.append(ended)
        withdrawn = [question for question in _questions if should_withdraw(question)]
        _questions[:] = [question for question in _questions if question not in withdrawn]
        for question in withdrawn:
            question.withdrawn.set()
        correlation_ids = [question.correlation_id for question in withdrawn if question.correlation_id]
    if not correlation_ids:
        return None
    return _in_background("pushary-gate-withdraw", _cancel_quietly, correlation_ids)


def _is_stale(question: Question) -> bool:
    return not question.claimed and question.has_expired()


def _claim(call: GatedCall) -> Optional[Question]:
    with _lock:
        if call.turn_id and (Turn(call.home, call.session_id, call.turn_id) in _ended_turns
                             or Turn(call.home, "", call.turn_id) in _ended_turns):
            return None
        for question in _questions:
            if not question.claimed and is_same_call(question.call, call):
                question.claimed = True
                question.claimed_at = time.monotonic()
                return question
        opened = Question(call)
        _questions.append(opened)
        return opened


def _open(question: Question, ask: Ask) -> Optional[Verdict]:
    question.note_read_started()
    answer = ask()
    correlation_id = str(answer.get("correlationId") or "")
    if answer.get("error") or not correlation_id:
        return UNAPPROVED
    with _lock:
        question.correlation_id = correlation_id
        withdrawn = question.withdrawn.is_set()
    if withdrawn:
        _cancel_quietly([correlation_id])
        return UNAPPROVED
    return _outcome_of(question, answer)


def _poll(question: Question, deadline: float) -> Optional[Verdict]:
    while not question.withdrawn.is_set() and time.monotonic() < deadline:
        question.note_read_started()
        wait = max(MIN_POLL_SECONDS, deadline - time.monotonic() - REQUEST_GRACE_SECONDS)
        try:
            answer = api.wait_for_answer(question.correlation_id, int(wait * 1000))
            outcome = None if _could_not_be_read(answer) else _outcome_of(question, answer)
        except Exception:
            outcome = None
        if outcome is not None:
            return outcome
        question.withdrawn.wait(min(POLL_PAUSE_SECONDS, max(0.0, deadline - time.monotonic())))
    return None


def _advance(question: Question, ask: Ask, deadline: float) -> None:
    try:
        outcome = None if question.correlation_id else _open(question, ask)
        question.outcome = outcome if outcome is not None else _poll(question, deadline)
    except Exception:
        question.outcome = UNAPPROVED
    finally:
        question.step_finished.set()


def _start_step(question: Question, ask: Ask, deadline: float) -> None:
    if not question.step_finished.is_set() or question.usable_outcome() is not None:
        return
    question.outcome = None
    question.step_finished.clear()
    context = contextvars.copy_context()
    context.run(identity.bind_only_session, question.call.session_id)
    threading.Thread(target=context.run, args=(_advance, question, ask, deadline),
                     name="pushary-gate-question", daemon=True).start()


def _collect(question: Question) -> Verdict:
    with _lock:
        if question.withdrawn.is_set():
            return UNAPPROVED
        outcome = question.usable_outcome()
        if outcome is None and can_be_retried(question.call) and not question.has_expired():
            question.claimed = False
            return WAITING
        if outcome is not None and not question.has_expired():
            _questions.remove(question)
            return outcome
    _withdraw(lambda open_question: open_question is question)
    return UNAPPROVED


def is_waiting_on(call: GatedCall) -> bool:
    with _lock:
        return any(not question.claimed and not question.has_expired() and is_same_call(question.call, call)
                   for question in _questions)


def _may_still_be_decided(question: Question) -> bool:
    return question.usable_outcome() is None and not question.withdrawn.is_set() and not question.has_expired()


def decide(call: GatedCall, budget_seconds: float, ask: Ask) -> Decision:
    deadline = time.monotonic() + budget_seconds
    question = _claim(call)
    if question is None:
        return Decision(UNAPPROVED)
    try:
        _withdraw(_is_stale)
        _await_step(question, ask, deadline)
    except Exception:
        _withdraw(lambda open_question: open_question is question)
        raise
    verdict = _collect(question)
    return Decision(verdict, question.deny_reason) if verdict == DENIED else Decision(verdict)


def _await_step(question: Question, ask: Ask, deadline: float) -> None:
    while _may_still_be_decided(question) and time.monotonic() < deadline:
        _start_step(question, ask, deadline)
        question.step_finished.wait(max(0.0, deadline - time.monotonic()))


def withdraw_turn(session_id: Optional[str], turn_id: Optional[str] = None) -> Optional[threading.Thread]:
    home = str(installation.hermes_home())

    def ended(question: Question) -> bool:
        return belongs_to_turn(question.call, home, str(session_id or ""), str(turn_id or ""))

    return _withdraw(ended, Turn(home, str(session_id or ""), str(turn_id)) if turn_id else None)
