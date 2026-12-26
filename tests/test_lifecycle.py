import unittest
from dataclasses import replace
from unittest.mock import patch

from review_harness.lifecycle import Response, Review, Snapshot, Step, explain, plan
from review_harness.rounds import review_round

A, B, C, D, BASE = (digit * 40 for digit in "abcde")


def answered(head, outcome, verdict="changes"):
    return Review(head, BASE, verdict, Response(head, BASE, outcome))


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.start = Snapshot(A, BASE, (), eligible=True, permitted=True, idle=True,
                              full_reviews=2, next_closing=False)
        self.clear = replace(self.start, history=(Review(A, BASE, "clear"),),
                             checks_and_dispositions_complete=True)

    def test_two_rounds_and_closing(self):
        self.assertEqual(plan(self.start), Step.REVIEW)
        state = self.start
        for head in (B, C):
            finding = Review(state.head, BASE, "changes")
            self.assertEqual(plan(replace(state, history=state.history + (finding,))), Step.RESPOND)
            history = state.history + (answered(state.head, "changed"),)
            self.assertEqual(plan(replace(state, history=history)), Step.HOLD)
            state = replace(state, history=history, head=head, next_closing=head == C)
            self.assertEqual(plan(state), Step.CLOSE_CHECK if head == C else Step.REVIEW)
        remaining = replace(state, history=history + (Review(C, BASE, "changes"),))
        self.assertEqual(plan(remaining), Step.ESCALATE)
        done = replace(state, history=history + (Review(C, BASE, "clear"),),
                       checks_and_dispositions_complete=True)
        self.assertEqual(plan(done), Step.HANDOFF)
        self.assertEqual(plan(replace(done, base=D)), Step.ESCALATE)
        self.assertEqual(plan(replace(done, head=D)), Step.ESCALATE)
        self.assertEqual(plan(replace(done, history=done.history * 2)), Step.ESCALATE)

    def test_no_code_needs_verified_disposition(self):
        state = replace(self.clear, history=(answered(A, "no_change", "clear"),))
        self.assertEqual(plan(state), Step.HANDOFF)
        self.assertEqual(plan(replace(state, checks_and_dispositions_complete=False)), Step.HOLD)
        self.assertEqual(plan(replace(state, history=(answered(A, "no_change"),))), Step.ESCALATE)

    def test_author_outcomes(self):
        for outcome, step in (("failed", Step.ESCALATE), ("cancelled", Step.ESCALATE),
                              ("pending", Step.HOLD), ("unknown", Step.HOLD)):
            self.assertEqual(plan(replace(self.clear, history=(answered(A, outcome, "clear"),))), step)

    def test_moved_base_invalidates_clearance_and_findings(self):
        for verdict in ("changes", "clear"):
            state = replace(self.clear, base=D, history=(Review(A, BASE, verdict),))
            self.assertEqual(plan(state), Step.REVIEW)
        self.assertEqual(plan(replace(state, next_closing=None)), Step.HOLD)
        self.assertEqual(plan(replace(state, full_reviews=1, next_closing=True)), Step.CLOSE_CHECK)

    def test_older_response_must_match_both_shas(self):
        for target in (Response(C, BASE, "changed"), Response(B, D, "changed")):
            old = Review(B, BASE, "changes", target)
            self.assertEqual(plan(replace(self.clear, history=(old,) + self.clear.history)), Step.HOLD)

    def test_scope_from_harness_cannot_widen_pilot(self):
        for limit, n, forced, size, expected in (
            (1, 1, False, 0, Step.CLOSE_CHECK), (1, 1, True, 0, Step.ESCALATE),
            (2, 2, False, 91, Step.ESCALATE), (3, 2, False, 0, Step.ESCALATE),
            (None, 1, False, 0, Step.REVIEW), (None, 2, False, 0, Step.ESCALATE),
        ):
            prior = [{"name": str(i), "commit": sha, "findings": [{}] * size}
                     for i, sha in enumerate((B, C)[:n])]
            # Isolate scope selection from the decision-log parser.
            with patch("review_harness.rounds.dispositions", return_value={}):
                info = review_round({"limits": {"full_reviews": limit}}, 42, prior, forced)
            history = tuple(Review(p["commit"], BASE, "clear") for p in reversed(prior))
            state = replace(self.start, history=history, full_reviews=info["full_reviews"],
                            next_closing=info["closing"])
            self.assertEqual(plan(state), expected)

    def test_unsafe_inputs(self):
        for field in ("eligible", "permitted", "idle"):
            for value in (False, None, "true", 1):
                for state in (self.start, self.clear):
                    self.assertEqual(plan(replace(state, **{field: value})), Step.HOLD)
        for change in (dict(head="deadbee"), dict(base=""), dict(history=None),
                       dict(history=(None,)), dict(history=(Review(A, BASE, "?"),)),
                       dict(full_reviews=True), dict(full_reviews=0)):
            self.assertEqual(plan(replace(self.clear, **change)), Step.HOLD)
        self.assertEqual(plan(replace(self.start, next_closing=True)), Step.HOLD)
        self.assertEqual(plan(replace(self.clear, exception=True)), Step.ESCALATE)

    def test_hold_reason_separates_wait_from_missing_evidence(self):
        waiting = explain(replace(self.clear, checks_and_dispositions_complete=False))
        missing = explain(replace(self.clear, history=None))
        self.assertEqual(waiting.step, missing.step)
        self.assertNotEqual(waiting.reason, missing.reason)
