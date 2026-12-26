import unittest
from dataclasses import replace

from review_harness.lifecycle import Snapshot, Step, plan


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.start = Snapshot("a"*40, 0, 0, eligible=True, permitted=True, idle=True)
        self.finding = replace(self.start, reviews=1, reviewed=self.start.head, verdict="changes")
        self.clear = replace(self.finding, verdict="clear", checks_and_dispositions_complete=True)

    def test_two_rounds_and_closing(self):
        self.assertEqual(plan(self.start), Step.REVIEW)
        current = self.finding
        for n, head in enumerate(("b"*40, "c"*40), 1):
            self.assertEqual(plan(current), Step.RESPOND)
            current = replace(current, responses=n, last_response_to=current.head)
            self.assertEqual(plan(current), Step.HOLD)
            current = replace(current, head=head)
            self.assertEqual(plan(current), Step.REVIEW if n == 1 else Step.CLOSE_CHECK)
            current = replace(current, reviewed=head, reviews=n+1)
        self.assertEqual(plan(current), Step.ESCALATE)
        clear = replace(current, verdict="clear", checks_and_dispositions_complete=True)
        self.assertEqual(plan(clear), Step.HANDOFF)
        self.assertEqual(plan(replace(clear, head="d"*40)), Step.ESCALATE)

    def test_incomplete_or_stale(self):
        self.assertEqual(plan(replace(self.clear, head="b"*40)), Step.REVIEW)
        self.assertEqual(plan(replace(self.clear, checks_and_dispositions_complete=False)), Step.HOLD)
        self.assertEqual(plan(replace(self.clear, exception=True)), Step.ESCALATE)
        self.assertEqual(plan(Snapshot("a"*40, 0, 0)), Step.HOLD)

    def test_guards(self):
        for field in ("eligible", "permitted", "idle"):
            for value in (False, None, "true", 1):
                for state in (self.start, self.finding, self.clear):
                    with self.subTest(field=field, value=value, state=state):
                        self.assertEqual(plan(replace(state, **{field: value})), Step.HOLD)

    def test_bad_history(self):
        for changes in (dict(reviews=True), dict(reviews=-1), dict(reviewed=None),
                        dict(verdict="unknown"), dict(head="deadbee"), dict(responses=1),
                        dict(reviews=0), dict(last_response_to="a"*40)):
            with self.subTest(changes=changes):
                self.assertEqual(plan(replace(self.clear, **changes)), Step.HOLD)
        self.assertEqual(plan(replace(self.clear, reviews=4)), Step.ESCALATE)
