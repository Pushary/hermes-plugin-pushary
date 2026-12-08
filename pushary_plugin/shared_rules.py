from __future__ import annotations

from typing import Callable, Dict, Literal, Mapping, NamedTuple, Optional

GATE_WIRE_VERSION = 1
GATE_SOURCE = "hermes"
CONSULT_TIMEOUT_SECONDS = 5.0
TOOL_INPUT_MAX_CHARACTERS = 32_000
REFUSAL_REASON_MAX = 2000
RULE_REFUSED_REASON = (
    "Pushary's rules refuse this call. Do not retry it or work around it; ask the user what to do instead."
)

ALLOW_KIND = "allow"
REFUSAL_KINDS = frozenset({"deny", "kill"})

Ruling = Literal["allow", "refuse", "ask"]
ALLOW: Ruling = "allow"
REFUSE: Ruling = "refuse"
ASK: Ruling = "ask"

RequestGate = Callable[[Dict[str, object], float], Optional[Mapping[str, object]]]


class GateRuling(NamedTuple):
    ruling: Ruling
    reason: str = ""


UNDECIDED = GateRuling(ASK)


class RuledCall(NamedTuple):
    tool_name: str
    tool_input: Mapping[str, str]
    cwd: Optional[str]
    session_id: Optional[str]
    machine_id: Optional[str]


def is_small_enough_to_send(tool_input: Mapping[str, str], cwd: Optional[str]) -> bool:
    return sum(len(value) for value in tool_input.values()) + len(cwd or "") <= TOOL_INPUT_MAX_CHARACTERS


def gate_request(call: RuledCall) -> Dict[str, object]:
    body: Dict[str, object] = {
        "v": GATE_WIRE_VERSION,
        "source": GATE_SOURCE,
        "toolName": call.tool_name,
        "toolInputs": [dict(call.tool_input)],
    }
    for field, value in (("cwd", call.cwd), ("sessionId", call.session_id), ("machineId", call.machine_id)):
        if value:
            body[field] = value
    return body


def _refusal_reason(reply: Mapping[str, object]) -> str:
    reason = reply.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()[:REFUSAL_REASON_MAX]
    return RULE_REFUSED_REASON


def ruling_of(reply: object) -> GateRuling:
    if not isinstance(reply, Mapping):
        return UNDECIDED
    kind = reply.get("kind")
    if not isinstance(kind, str):
        return UNDECIDED
    if kind == ALLOW_KIND:
        return GateRuling(ALLOW)
    if kind in REFUSAL_KINDS:
        return GateRuling(REFUSE, _refusal_reason(reply))
    return UNDECIDED


def consult(call: RuledCall, timeout_seconds: float, request_gate: RequestGate) -> GateRuling:
    if timeout_seconds <= 0 or not is_small_enough_to_send(call.tool_input, call.cwd):
        return UNDECIDED
    try:
        return ruling_of(request_gate(gate_request(call), timeout_seconds))
    except Exception:
        return UNDECIDED
