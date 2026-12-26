"""Offline review queue planner. No GitHub, model, shell or credential access."""

import re
from dataclasses import dataclass
from enum import Enum


class Step(Enum):
    HOLD = "hold"
    REVIEW = "review"
    RESPOND = "respond"
    CLOSE_CHECK = "closing review"
    ESCALATE = "needs decision"
    HANDOFF = "manual merge candidate"


@dataclass(frozen=True)
class Decision:
    step: Step
    reason: str


@dataclass(frozen=True)
class Response:
    # Target of the response, not the resulting commit.
    head: str
    base: str
    outcome: str  # pending, failed, cancelled, changed, no_change


@dataclass(frozen=True)
class Review:
    head: str
    base: str
    verdict: str  # clear or changes, after independently verified dispositions
    response: Response | None = None


@dataclass(frozen=True)
class Snapshot:
    head: str
    base: str
    history: tuple[Review, ...] | None = None  # oldest first, None = unavailable
    eligible: bool = False
    permitted: bool = False
    idle: bool = False
    checks_and_dispositions_complete: bool = False
    exception: bool = False
    # From rounds.review_round on this exact archive. Never infer closing
    # from the count alone: /review full and oversized histories widen scope.
    full_reviews: int | None = None
    next_closing: bool | None = None


def _sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) is not None


def explain(s: Snapshot) -> Decision:
    """Return a proposed step with its reason. No step grants authority."""
    if s.eligible is not True:
        return Decision(Step.HOLD, "ineligible or eligibility unknown")
    if s.exception is not False:
        return Decision(Step.ESCALATE, "scope, disagreement or retry exception")
    if s.permitted is not True:
        return Decision(Step.HOLD, "permission, schedule or budget unverified")
    if s.idle is not True:
        return Decision(Step.HOLD, "assigned worker, pending fix or unknown job state")
    if not _sha(s.head) or not _sha(s.base):
        return Decision(Step.HOLD, "missing or invalid current head/base")
    if not isinstance(s.history, tuple):
        return Decision(Step.HOLD, "review history unavailable")
    if s.full_reviews is not None and (type(s.full_reviews) is not int or s.full_reviews < 1):
        return Decision(Step.HOLD, "invalid project limit")

    # The portfolio ceiling can tighten a project limit, never expand it.
    limit = min(s.full_reviews or 2, 2)
    count = len(s.history)
    if count > limit + 1:
        return Decision(Step.ESCALATE, "review history exceeds pilot cap")
    for index, review in enumerate(s.history):
        if (not isinstance(review, Review) or not _sha(review.head)
                or not _sha(review.base) or review.verdict not in ("clear", "changes")):
            return Decision(Step.HOLD, "invalid independent review record")
        response = review.response
        if response is None:
            continue
        if (not isinstance(response, Response) or response.head != review.head
                or response.base != review.base):
            return Decision(Step.HOLD, "response target does not match its review")
        if index >= limit:
            return Decision(Step.ESCALATE, "response beyond remediation cap")
        if response.outcome in ("failed", "cancelled"):
            return Decision(Step.ESCALATE, "author attempt failed or was cancelled")
        if response.outcome == "pending":
            return Decision(Step.HOLD, "author response pending")
        if response.outcome not in ("changed", "no_change"):
            return Decision(Step.HOLD, "unknown author outcome")
        if response.outcome == "changed":
            following = s.history[index + 1] if index + 1 < count else None
            next_head = following.head if isinstance(following, Review) else s.head
            if next_head == review.head:
                return Decision(Step.HOLD, "changed response lacks a new revision")

    last = s.history[-1] if count else None
    if last is None or (last.head, last.base) != (s.head, s.base):
        if count > limit:
            return Decision(Step.ESCALATE, "revision changed after final check")
        if type(s.next_closing) is not bool:
            return Decision(Step.HOLD, "next review scope unknown")
        if s.next_closing and (s.full_reviews is None or count < s.full_reviews):
            return Decision(Step.HOLD, "closing scope conflicts with project policy")
        if count == limit and not s.next_closing:
            return Decision(Step.ESCALATE, "full review would exceed pilot cap")
        reason = "initial review" if not last else "head or base changed"
        return Decision(Step.CLOSE_CHECK if s.next_closing else Step.REVIEW, reason)

    if last.verdict == "changes":
        if last.response is not None:
            return Decision(Step.ESCALATE, "no-code reply left unresolved findings")
        if count > limit:
            return Decision(Step.ESCALATE, "findings remain after closing review")
        return Decision(Step.RESPOND, "unanswered findings on current revision")
    if s.checks_and_dispositions_complete is not True:
        return Decision(Step.HOLD, "checks or dispositions outstanding")
    return Decision(Step.HANDOFF, "current head and base independently cleared")


def plan(s: Snapshot) -> Step:
    return explain(s).step
