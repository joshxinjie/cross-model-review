from dataclasses import dataclass, field


@dataclass
class Completion:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    # Tool calls the agent's sandbox refused, as {"tool": str, "command": str} with secrets redacted (Claude Code
    # reports them; other providers leave this empty).
    denials: list[dict] = field(default_factory=list)


class Provider:
    """messages: [{"role": "user" | "assistant", "content": str}, ...], alternating, starting with user."""

    model: str = ""
    # A hard limit on one request's length in characters, when the provider has one (Codex). None: no such limit;
    # the token budget in limits.max_input_tokens is the only bound.
    max_input_chars: int | None = None

    def request_chars(self, system: str, messages: list[dict]) -> int:
        """Length of the request the provider would send for these inputs (override for wrappers)."""
        return len(system) + sum(len(m["content"]) for m in messages)

    def complete(self, system: str, messages: list[dict], max_output_tokens: int) -> Completion:
        raise NotImplementedError
