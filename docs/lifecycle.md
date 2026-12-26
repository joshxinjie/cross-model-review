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
   attempts separately. A missing archive, a changed base without a new check, stale
   author identity or ambiguous chronology means hold. Treat an assigned worker, a pending
   response PR, a scheduled response or uncertain job state as busy.
4. Map only independently verified completed reviews. Use changes for actionable
   in-scope findings, clear after disposition, and exception for scope, disagreement
   or repeated failure. Missing evidence stays unknown. Require all checks, source
   receipts, dispositions and conflict checks on the current revision for handoff.
5. The default cap is two full reviews with up to two author rounds, then one
   independent closing review. Stop sooner on verified completion. Every merge,
   including a fix into a parent, remains manual.

## Before dispatch can be enabled

Replay anonymised cases against actual project gates. Reconcile duplicate event deliveries,
cancelled jobs and late checks. Preserve the existing manual command path. Before any
future effect, atomically reserve the repo, PR, base, head, step and round with a durable
unique key and re-read the grant, policy and remote state. Hold on timeout until reconciled.
A replay must never bypass reservations on a policy version change. Verify the resulting
job and revision independently. Disable the consumer and drain pending reservations to
roll back. Each adapter, workflow and consumer pin requires separate reviewed changes.
