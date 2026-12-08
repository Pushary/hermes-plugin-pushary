import unittest

from pushary_plugin import shared_rules

CD_CALL = shared_rules.RuledCall("terminal", {"command": "cd src"}, None, "s1", "m1")


class GateReplyTest(unittest.TestCase):
    def test_only_an_explicit_allow_lets_the_call_run(self):
        self.assertEqual(shared_rules.ruling_of({"kind": "allow", "source": "allowlist"}), shared_rules.GateRuling(shared_rules.ALLOW))

    def test_a_deny_and_the_kill_switch_refuse_with_the_routes_reason(self):
        for kind in ("deny", "kill"):
            with self.subTest(kind):
                self.assertEqual(shared_rules.ruling_of({"kind": kind, "reason": " Stopped by your rule. "}),
                                 shared_rules.GateRuling(shared_rules.REFUSE, "Stopped by your rule."))

    def test_a_refusal_without_a_readable_reason_still_refuses(self):
        for reason in (None, "", "   ", 7):
            with self.subTest(reason):
                self.assertEqual(shared_rules.ruling_of({"kind": "deny", "reason": reason}),
                                 shared_rules.GateRuling(shared_rules.REFUSE, shared_rules.RULE_REFUSED_REASON))

    def test_ask_no_opinion_and_anything_unreadable_leave_the_question_to_the_plugin(self):
        for reply in ({"kind": "ask", "deadlineSeconds": 50}, {"kind": "no_opinion", "reason": "unavailable"},
                      {"kind": "approve"}, {"kind": ["allow"]}, {"allow": True}, {}, None, "allow", ["allow"], 1):
            with self.subTest(reply):
                self.assertEqual(shared_rules.ruling_of(reply), shared_rules.UNDECIDED)


class ConsultTest(unittest.TestCase):
    def test_sends_one_hermes_call_with_only_the_fields_it_was_given(self):
        sent = []
        call = shared_rules.RuledCall("terminal", {"command": "ls"}, "/work", "s1", None)
        shared_rules.consult(call, 2.0, lambda body, timeout: sent.append((body, timeout)) or {"kind": "allow"})
        self.assertEqual(sent, [({"v": 1, "source": "hermes", "toolName": "terminal", "toolInputs": [{"command": "ls"}],
                                  "cwd": "/work", "sessionId": "s1"}, 2.0)])

    def test_a_failing_transport_is_never_an_approval(self):
        def broken(body, timeout):
            raise OSError("down")

        self.assertEqual(shared_rules.consult(CD_CALL, 2.0, broken), shared_rules.UNDECIDED)
        self.assertEqual(shared_rules.consult(CD_CALL, 2.0, lambda body, timeout: None), shared_rules.UNDECIDED)

    def test_does_not_ask_the_route_without_time_or_for_an_oversized_call(self):
        def must_not_send(body, timeout):
            raise AssertionError("sent")

        huge = shared_rules.RuledCall("terminal", {"command": "x" * (shared_rules.TOOL_INPUT_MAX_CHARACTERS + 1)}, None, None, None)
        self.assertEqual(shared_rules.consult(CD_CALL, 0.0, must_not_send), shared_rules.UNDECIDED)
        self.assertEqual(shared_rules.consult(huge, 2.0, must_not_send), shared_rules.UNDECIDED)


if __name__ == "__main__":
    unittest.main()
