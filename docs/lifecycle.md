# Review queue pilot

This module computes a proposed next step from trusted local evidence. No workflows import it.
Run the synthetic cases with `python -m unittest discover -s tests -p test_lifecycle.py`.

## Admission contract for a future adapter

1. Resolve the current base and exact head from GitHub. Restrict to explicitly enabled,
   open, same-repository, non-draft parent PRs. Reject forks, response branches,
   sensitive changes and specialist work. Recompute eligibility after any change.
2. Read maintained policy from the trusted base. Verify the owner grant, expiry,
   revocation, work window, remaining budget and independent reviewer identity.
   A stricter project rule always wins. Comments and labels cannot grant permission.
3. Derive the review history from verified records across revisions, including failed
   attempts separately. A missing archive, stale
   author identity or ambiguous chronology means hold. Treat an assigned worker, a pending
   response PR, a scheduled response or uncertain job state as busy.
4. Map only independently verified completed reviews. Use changes for actionable
   in-scope findings, clear after disposition, and exception for scope, disagreement
   or repeated failure. Missing evidence stays unknown. Require all checks, source
   receipts, dispositions and conflict checks on the current revision for handoff.
5. The default cap is two full reviews with up to two author rounds, then one
   independent closing review. Stop sooner on verified completion. Every merge,
   including a fix into a parent, remains manual.

## Evidence and review scope

The offline Snapshot interface now takes the current head and base plus an
oldest-first tuple of Review records. Unknown history is None. Only a verified
empty archive is (). Match each author attempt to its review by immutable
review identifier before constructing a Response. Preserve the target head
and base from that review, never substitute current values. Multiple attempts
on one review, uncertain ordering, missing historical base or unverified
identity must block admission. Do not populate history from PR comments alone.

Use full_reviews and closing (as next_closing) from rounds.review_round on
the same trusted archive. Check its number equals len(history) + 1. A missing
project setting means full reviews only. A forced full review, oversized
history or a project limit above two cannot silently widen the pilot.
Escalate when the remaining slot is closing-only but the harness requires
a full review. A changed base or head requires fresh review within these
bounds. A response marked changed must be visible on a new head.

A verified no_change reply may leave the head unchanged. Only independent
clearance plus all current checks permits a manual handoff. Outstanding
findings after that reply, failed and cancelled attempts need a decision.
Pending attempts hold. Use explain(snapshot) for the step and its reason,
or plan(snapshot) for the step alone. No state here schedules retries.

## Before dispatch can be enabled

Replay anonymised cases against actual project gates. Reconcile duplicate event deliveries,
cancelled jobs and late checks. Preserve the existing manual command path. Before any
future effect, atomically reserve the repo, PR, base, head, step and round with a durable
unique key and re-read the grant, policy and remote state. Hold on timeout until reconciled.
A replay must never bypass reservations on a policy version change. Verify the resulting
job and revision independently. Disable the consumer and drain pending reservations to
roll back. Each adapter, workflow and consumer pin requires separate reviewed changes.
