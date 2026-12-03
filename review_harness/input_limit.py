"""Fit a review request under a provider's hard input limit in characters (the Codex CLI's).

The context pack is sized in estimated tokens (limits.max_input_tokens), but Codex refuses any single input over
1,048,576 characters, and a 400,000-token pack can be about 1.6M. So before the first call this measures the real
request (the provider's wrapper, instructions, schema and pack), and only if it is over the limit drops whole files in
the pack's own priority order (highest priority number first, largest first) until it fits, with room kept for one
validation retry. Files the pack marks as required (priority 0: the diff, the PR description, the review process's
own files) are never dropped here; if they alone don't fit, the review stops before the provider is called.
"""

from .context import CHARS_PER_TOKEN, render
from .prompt import build_prompt

RETRY_FEEDBACK_CHARS = 8_000          # the validation feedback a retry adds (30 errors at most, each one line)


class InputTooLarge(RuntimeError):
    """The required context alone is over the provider's limit; the provider was not called."""


def retry_reserve(cfg: dict) -> int:
    """Room for one validation retry, which adds the previous reply (bounded by the output limit) and feedback."""
    return cfg["limits"]["max_output_tokens"] * CHARS_PER_TOKEN + RETRY_FEEDBACK_CHARS


def fit_request(root, cfg: dict, pack: dict, measure, limit: int, reviewer: str = "the reviewer") -> dict | None:
    """measure(system, messages) -> characters the provider would send. Updates pack in place (text, files, dropped,
    tokens, items) and returns a record of what was left out, or None when the request already fits."""
    target = limit - retry_reserve(cfg)
    # The token-budget pass (context.fit_to_budget) truncates a required item rather than drop it. Behind a hard
    # limit that would be a review of part of the diff or instructions presented as whole, so stop instead.
    cut = [d for d in pack["dropped"] if d.endswith(" (truncated)")]
    if cut:
        raise InputTooLarge(
            f"Required context for {reviewer} was already cut to fit the size budget ({', '.join(cut)}), so the "
            "reviewer was not called. " + _smaller_scope(pack))

    def size() -> int:
        system, user = build_prompt(root, cfg, pack)
        return measure(system, [{"role": "user", "content": user}])

    before = size()
    if before <= target:
        return None
    items = list(pack.get("items") or [])
    omitted: list[str] = []
    now = before
    while now > target:
        optional = [k for k, it in enumerate(items) if it.priority > 0]
        if not optional:
            required = sum(len(it.text) for it in items) if items else len(pack["text"])
            raise InputTooLarge(
                f"The required context for {reviewer} (instructions, review files, the diff and PR description: about "
                f"{required:,} characters of material, {now:,} in the full request) is over its {limit:,}-character "
                f"input limit once room for one retry is kept, so the reviewer was not called. " + _smaller_scope(pack))
        excess = now - target
        optional.sort(key=lambda k: (items[k].priority, len(items[k].text)), reverse=True)
        removed, gone = 0, set()
        for k in optional:                          # drop enough in one go, then measure again
            gone.add(k)
            removed += len(items[k].text) + len(items[k].label) + 14
            if removed >= excess:
                break
        omitted += [items[k].label for k in sorted(gone, key=lambda k: optional.index(k))]
        items = [it for k, it in enumerate(items) if k not in gone]
        pack.update(text=render(items), files=[it.label for it in items], items=items,
                    tokens=sum(it.tokens for it in items))
        pack["dropped"] = [d for d in pack["dropped"] if not d.endswith(" (input limit)")] \
            + [f"{label} (input limit)" for label in omitted]
        now = size()
    return {"limit_chars": limit, "target_chars": target, "request_chars_before": before,
            "request_chars_after": now, "omitted": omitted}


def _smaller_scope(pack: dict) -> str:
    return ("Review a smaller pull request (split it), or ask for another reviewer." if pack["scope"] == "pr" else
            "Review a smaller scope: run the project review on fewer areas.")


CUT_REPLY = "\n[... the rest of your previous reply was cut by the review harness to fit the input limit ...]"


def retry_messages(system: str, messages: list[dict], reply: str, feedback: str, measure,
                   limit: int | None) -> tuple[list[dict] | None, bool]:
    """The conversation for a validation retry: messages, the previous reply, the feedback. The reply's length is not
    bounded by the provider (Codex ignores max_output_tokens), so behind a hard limit the assembled retry is measured
    and, when it doesn't fit, only as much of the reply as fits is kept. Returns (messages, reply_cut); messages is
    None when not even the feedback fits, and then no retry is made."""
    full = messages + [{"role": "assistant", "content": reply}, {"role": "user", "content": feedback}]
    if not limit or measure(system, full) <= limit:
        return full, False
    bare = messages + [{"role": "assistant", "content": CUT_REPLY.strip()}, {"role": "user", "content": feedback}]
    room = limit - measure(system, bare) - 256
    if room <= 0:
        return None, True
    cut = messages + [{"role": "assistant", "content": reply[:room] + CUT_REPLY}, {"role": "user", "content": feedback}]
    return (cut if measure(system, cut) <= limit else None), True
