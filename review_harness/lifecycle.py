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
class Snapshot:
    # Trusted adapter inputs only. Unknown evidence must never imply success.
    head: str
    reviews: int  # completed independent reviews across all revisions
    responses: int  # author rounds already started across all revisions
    eligible: bool = False  # open, non-draft, same repo, ordinary parent, opt-in
    permitted: bool = False  # current scope, schedule, budget and provider gates
    idle: bool = False  # no pending job, fix PR or assigned author
    reviewed: str | None = None
    verdict: str | None = None  # normalized only after checking reviewer provenance
    last_response_to: str | None = None
    checks_and_dispositions_complete: bool = False
    exception: bool = False  # disagreement, exhausted retries or scope growth


def _sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) is not None


def plan(s: Snapshot) -> Step:
    """Return one advisory step. No step authorizes dispatch or merge."""
    if not _sha(s.head) or s.eligible is not True:
        return Step.HOLD
    if s.exception is not False:
        return Step.ESCALATE
    if s.permitted is not True or s.idle is not True:
        return Step.HOLD
    if any(type(n) is not int or n < 0 for n in (s.reviews, s.responses)):
        return Step.HOLD
    if s.reviews > 3 or s.responses > 2 or s.responses > s.reviews:
        return Step.ESCALATE
    if s.responses:
        if not _sha(s.last_response_to) or s.last_response_to == s.head:
            return Step.HOLD
    elif s.last_response_to is not None:
        return Step.HOLD
    if s.reviews == 0:
        if s.reviewed is not None or s.verdict is not None:
            return Step.HOLD
        return Step.REVIEW
    if not _sha(s.reviewed) or s.verdict not in ("clear", "changes"):
        return Step.HOLD
    if s.responses == s.reviews and s.last_response_to != s.reviewed:
        return Step.HOLD
    if s.reviewed != s.head:
        if s.reviews == 3:
            return Step.ESCALATE
        return Step.CLOSE_CHECK if s.reviews == 2 else Step.REVIEW
    if s.verdict == "changes":
        if s.reviews == 3 or s.responses == 2:
            return Step.ESCALATE
        return Step.RESPOND
    if s.checks_and_dispositions_complete is True:
        return Step.HANDOFF
    return Step.HOLD
