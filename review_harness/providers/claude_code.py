"""Claude Code CLI in print mode, authenticated with a Claude subscription token (CLAUDE_CODE_OAUTH_TOKEN).

Uses subscription usage instead of API credits. Two modes:
- "review": the reviewer can look things up and run the tests; read-only tools plus a short list of safe commands.
- "respond": the author can also edit files and run Python to apply fixes, but never the review machinery itself
  (the project's protected paths, review/config.yaml), and never commit or push: the workflow does that, as a pull request.
Neither mode gets the GitHub token. The reviewer may search the web (to check and cite outside facts, per REVIEW.md)
but not fetch pages; the author gets neither.

Commands run in Claude Code's own sandbox: no network, writes only in the checkout and temp folders, .git read-only, and
no view of the processes that hold the subscription token. The CLI runs in restricted mode, so the checkout's own settings,
hooks and MCP servers are never loaded, and the file tools stay inside the checkout.
An organization's managed settings outrank the harness's, so the harness doesn't assume its sandbox is the one in force: a
guard checks it from inside the session, before every command (see GUARD). Settings that remove the guard as well are
only detected after a command has run.
"""

import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from ..config import ROOT, agent_env_extra, load_config, protected_paths, schema_path
from .base import Completion, Provider

READ_TOOLS = ["Read", "Grep", "Glob"]
TEST_COMMANDS = ["python -m pytest", "python3 -m pytest", "pytest"]
SAFE_COMMANDS = ["Bash(git diff *)", "Bash(git log *)", "Bash(git show *)", "Bash(ls *)",
                 *(f"Bash({c} *)" for c in TEST_COMMANDS)]
EDIT_TOOLS = ["Edit", "Write"]
RESPOND_COMMANDS = ["Bash(git status *)", "Bash(python *)", "Bash(python3 *)"]
# The author may not change how reviews work or what the reviewer decided (config.protected_paths); respond.py also
# reverts any such change.


MIN_ATTEMPT_SECONDS = 60          # a retry with less time than this would only time out
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "CI")


def kill_tree(proc) -> None:
    """Kill the CLI and everything it started. npm launchers start the real binary as a child, so killing only the
    launcher leaves the child holding the output pipe open and the reader waiting forever."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def agent_env(secret: str, environ=os.environ, extra: dict | None = None) -> dict:
    """Only what the CLI needs, plus the subscription token. Never the GitHub token or an API key: an API key would
    switch Claude Code to API billing, and the agent has no business with GitHub write access."""
    env = {k: environ[k] for k in PASS_ENV if k in environ}
    env.update(extra or {})                       # the project's agent_env settings (never credentials)
    # A token copied from a terminal can pick up a line break where the terminal wrapped it; tokens never contain
    # whitespace, so drop any.
    env[secret] = "".join(environ[secret].split())
    return env


def sandbox_settings(git_dirs: tuple[str, ...] = ()) -> dict:
    """Claude Code settings that put every Bash command in its sandbox. If the sandbox can't start, the CLI stops
    instead of running a PR's code without it. git_dirs stay read-only: later workflow steps run git with a token."""
    return {"sandbox": {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                        "autoAllowBashIfSandboxed": False, "network": {"allowedDomains": []},
                        "filesystem": {"denyWrite": list(git_dirs)}}}


def git_dirs(work_dir: Path) -> tuple[str, ...]:
    """The checkout's git folder and, for a linked worktree (`/respond`), the main one it shares. An error if they can't
    be found: without them the session would start with the git folder writable."""
    r = subprocess.run(["git", "-C", str(work_dir), "rev-parse", "--path-format=absolute", "--git-dir",
                        "--git-common-dir"], capture_output=True, text=True)
    found = r.stdout.split("\n")[:-1]
    if r.returncode != 0 or len(found) != 2 or not all(Path(d).is_dir() for d in found):
        raise RuntimeError("Claude Code was not started: could not find the checkout's git folder, so it can't be kept "
                           "read-only.")
    return tuple(dict.fromkeys(found))


# Claude Code runs this in place of every Bash command (CLAUDE_CODE_SHELL_PREFIX), inside whatever sandbox the session
# really has, with the command as its one argument. It runs the command only if that sandbox does its job.
GUARD = r"""#!/bin/sh
no() { echo "@NONCE@ REFUSED: $1"; exit 126; }
pid=$(readlink /proc/self/ns/pid) && net=$(readlink /proc/self/ns/net) || no "can't tell whether this is a sandbox"
[ "$pid" != "@PID@" ] || no "the harness's processes are visible"
[ "$net" != "@NET@" ] || no "the runner's network is reachable"
for f in /proc/[0-9]*/environ; do
  if { tr '\0' '\n' < "$f"; } 2>/dev/null | grep -q '^@SECRET@='; then no "the Claude login is visible"; fi
done
for d in "$0" @GIT_DIRS@; do [ ! -w "$d" ] || no "the git folder or this check is writable"; done
echo "@NONCE@ ok"
exec /bin/bash -c "$1"
"""


def write_guard(folder: Path, nonce: str, secret: str, read_only: tuple[str, ...]) -> Path:
    path = folder / "guard"
    text = GUARD
    for name, value in (("NONCE", nonce), ("PID", os.readlink("/proc/self/ns/pid")), ("SECRET", secret),
                        ("NET", os.readlink("/proc/self/ns/net")), ("GIT_DIRS", " ".join(map(shlex.quote, read_only)))):
        text = text.replace(f"@{name}@", value)
    path.write_text(text)
    path.chmod(0o500)
    return path


MANAGED_SETTINGS = Path("/etc/claude-code")


def check_managed_settings(folder: Path = MANAGED_SETTINGS) -> None:
    """The runner's own managed settings outrank the harness's. Stop before the login is used if they touch what the
    isolation depends on: with the sandbox and the guard both switched off, a first command would run before the stream
    showed it. Settings that an organization delivers through the login can't be read here."""
    for path in [folder / "managed-settings.json", *sorted((folder / "managed-settings.d").glob("*.json"))]:
        try:
            found = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError):
            found = None
        env = found.get("env", {}) if isinstance(found, dict) else None
        if not isinstance(env, dict) or "sandbox" in found or "CLAUDE_CODE_SHELL_PREFIX" in env:
            raise RuntimeError(f"Claude Code was not started: {path} changes its sandbox, or can't be read, and would "
                               "override the harness's settings.")


class IsolationError(RuntimeError):
    """The session ran, or tried to run, a command outside the sandbox. Its answer is never used."""


# What bubblewrap, or the helper Claude Code runs inside it, prints first when the sandbox can't start.
SANDBOX_FAILED = re.compile(r"(?:Exit code \d+\n)?(bwrap|apply-seccomp): ")
# What the run says about it. Fixed text, never the output itself: a PR's code could have written that.
SANDBOX_STAGE = {"bwrap": "bubblewrap could not create it",
                 "apply-seccomp": "the machine refused the second step, a sandbox inside bubblewrap's"}


def check_guarded(event: dict, calls: dict[str, str], nonce: str) -> None:
    """Every Bash call must show that the guard let it run, or that it never ran. Called for each event of the stream.
    calls maps each tool call's ID to what is known about it, and keeps the evidence once found. This detects a missing
    guard; it can't undo what already ran."""
    unguarded = ("Claude Code was stopped: a command ran, or may have run, without the harness's sandbox check. Its "
                 "sandbox may have failed to start, or an organization's managed Claude settings may have replaced the "
                 "harness's.")
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind not in ("tool_use", "tool_result"):
            continue
        # One ID, one call, one result: otherwise one call's evidence could cover another's. All tools share the IDs.
        call = block.get("id" if kind == "tool_use" else "tool_use_id")
        expected = None if kind == "tool_use" else ("no result", "other tool")
        known = calls.get(call) if isinstance(call, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", call) else "bad ID"
        if (known is not None) if expected is None else (known not in expected):
            raise IsolationError("Claude Code was stopped: a tool call's ID was missing, malformed, repeated or unknown, "
                                 "so the harness can't tell which commands had its sandbox check.")
        if kind == "tool_use":
            calls[call] = "no result" if block.get("name") == "Bash" else "other tool"
            continue
        if known == "other tool":
            calls[call] = "other tool, answered"
            continue
        output = block.get("content")
        text = output if isinstance(output, str) else "\n".join(
            str(c.get("text", "")) for c in output or [] if isinstance(c, dict))
        refused = re.search(re.escape(nonce) + r" REFUSED: (.*)", text)
        if refused:
            raise IsolationError(f"Claude Code was stopped: its sandbox was not in force ({refused.group(1)}). An "
                                 "organization's managed Claude settings may have replaced the harness's.")
        if f"{nonce} ok" in text:
            calls[call] = "guarded"
            continue
        # The CLI's own record about this call. It sits beside the output, where a command's text can't reach it.
        metas = event.get("tool_result_meta")
        metas = [m for m in metas if isinstance(m, dict) and m.get("id") == call] if isinstance(metas, list) else []
        meta = metas[0] if len(metas) == 1 else {}
        decision = meta.get("permission_decision")
        decision = decision.get("decision") if isinstance(decision, dict) else None
        if block.get("is_error") is True and meta.get("input_invalid") is True and decision is None:
            calls[call] = "rejected"                       # the call itself was malformed, so nothing was started
        elif block.get("is_error") is True and meta.get("non_execution_kind") and decision == "reject":
            calls[call] = "reported denied"                # must also be in the final result's list of denied calls
        elif block.get("is_error") is True and (failed := SANDBOX_FAILED.match(text)):
            # Only a likelier explanation: a command could print the same line, so the run stops either way.
            raise IsolationError("Claude Code was stopped: its sandbox probably can't start on this machine, so the PR's "
                                 f"commands can't run safely. Likely reason: {SANDBOX_STAGE[failed.group(1)]}.")
        else:
            raise IsolationError(unguarded)
    if event.get("type") == "result":
        denials = event.get("permission_denials")
        for d in denials if isinstance(denials, list) else []:
            call = d.get("tool_use_id") if isinstance(d, dict) and d.get("tool_name") == "Bash" else None
            if isinstance(call, str) and calls.get(call) == "reported denied":
                calls[call] = "denied"
        if any(state in ("no result", "reported denied") for state in calls.values()):
            raise IsolationError(unguarded)


def cli_schema(schema: dict) -> dict:
    """The CLI's validator rejects meta-schema URLs; the schema itself is unchanged."""
    return {k: v for k, v in schema.items() if k not in ("$schema", "$id")}


def env_prefixed_rules(commands: list[str], settings: dict | None) -> list[str]:
    """The same commands written with the project's agent_env settings in front (`TRADELAB_PROVIDER=synthetic python
    -m pytest -q`). The settings are already in the agent's environment, but models copy the repo's documented
    command line, and Claude Code matches rules on the command's text: the prefixed form was denied, so reviewers
    reported that they could not run the tests (trading-lab #32, #35, #37)."""
    if not settings:
        return []
    prefixes = [f"{k}={v}" for k, v in settings.items()]
    if len(prefixes) > 1:
        prefixes.append(" ".join(prefixes))
    return [f"Bash({p} {c[len('Bash('):]}" for p in prefixes for c in commands]


def command_hint(mode: str, settings: dict | None) -> str:
    """Appended to the system prompt: which command lines run, so the agent doesn't spend turns on denied ones."""
    tests = "`python -m pytest -q` (or a file, or `-k`)"
    have = (" These settings are already in your environment: " + ", ".join(f"`{k}={v}`" for k, v in settings.items())
            + "; do not put them in front of commands.") if settings else ""
    if mode == "respond":
        return ("\n\n## Running commands\n\nRun the tests with " + tests + "; you may also run `python ...` scripts and "
                "read-only git commands (`git diff`, `git log`, `git show`, `git status`)." + have + " You cannot "
                "commit, push, reset, check out or delete files; the workflow commits your edits.\n\n"
                "To run a code sketch or a stub, use this form from the start: write it to a file under `/tmp` with "
                "the Write tool (for example `/tmp/check/run.py`), then run `python /tmp/check/run.py` as one command. "
                "Don't write scratch files in the repository: they would end up in the fix PR. If a command is "
                "denied, don't repackage it to get round the denial: report that check as `blocked` in "
                "`verification` and say what was denied.\n")
    return ("\n\n## Running commands\n\nYou may run the tests with " + tests + " and read-only git commands (`git diff`, "
            "`git log`, `git show`), plus `ls`. Anything else is denied without asking." + have
            + " If a command is denied, say what you could not run; do not report that the tests fail.\n")


def protected_rules(protected) -> list[str]:
    rules = []
    for path in protected:
        target = f"./{path}**" if path.endswith("/") else f"./{path}"
        rules += [f"Edit({target})", f"Write({target})"]
    return rules


def build_command(model: str, system_file: str, schema: dict, max_turns: int, mode: str = "review",
                  protected=(".github/", "review/", "reviews/", "REVIEW.md"), settings: dict | None = None,
                  read_only: tuple[str, ...] = ()) -> list[str]:
    tests = [f"Bash({c} *)" for c in TEST_COMMANDS]
    if mode == "review":
        tools = READ_TOOLS + ["Bash", "WebSearch"]
        allowed = READ_TOOLS + SAFE_COMMANDS + env_prefixed_rules(tests, settings) + ["WebSearch"]
        denied = ["Edit", "Write", "NotebookEdit", "WebFetch"]
    elif mode == "respond":
        tools = READ_TOOLS + EDIT_TOOLS + ["Bash"]
        allowed = (READ_TOOLS + EDIT_TOOLS + SAFE_COMMANDS + RESPOND_COMMANDS
                   + env_prefixed_rules(tests + RESPOND_COMMANDS[1:], settings))
        denied = ["NotebookEdit", "WebSearch", "WebFetch", "Bash(git commit *)", "Bash(git push *)", "Bash(git reset *)",
                  "Bash(git checkout *)", "Bash(rm *)", *protected_rules(protected)]
    else:
        raise ValueError(f"unknown mode {mode!r}")
    return ["claude", "-p",
            "--model", model,
            "--output-format", "json",
            # Nothing the PR ships may configure its own review: a project's settings can start commands (hooks) and
            # its .mcp.json a server, both outside the sandbox and before the model's first turn.
            "--restricted", "--strict-mcp-config",
            "--settings", json.dumps(sandbox_settings(read_only)),
            "--append-system-prompt-file", system_file,
            "--json-schema", json.dumps(cli_schema(schema)),
            "--tools", ",".join(tools),
            "--allowedTools", *allowed,
            "--disallowedTools", *denied, "mcp__*",
            "--permission-prompts", "none",       # anything not allowed above is denied, never waited on
            "--max-turns", str(max_turns),
            "--no-session-persistence"]


def flatten(messages: list[dict]) -> str:
    """The CLI takes one prompt; fold a retry conversation into it."""
    if len(messages) == 1:
        return messages[0]["content"]
    parts = [messages[0]["content"]]
    for m in messages[1:]:
        label = "Your previous reply" if m["role"] == "assistant" else "Feedback"
        parts.append(f"\n\n===== {label} =====\n{m['content']}")
    return "".join(parts)


SECRET_PATTERNS = [
    re.compile(r"\b(?:gh[opsur]_|github_pat_)[A-Za-z0-9_]{16,}"),                 # GitHub tokens
    re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}"),                               # API keys
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),                                # Slack tokens
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                                          # AWS key IDs
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),                           # Authorization: Bearer …
    re.compile(r"[A-Za-z0-9+/_=-]{40,}"),                                          # any long opaque string
]
SECRET_ASSIGNMENT = re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|KEY|SECRET|AUTH|PASSWORD|PASSWD)[A-Z0-9_]*)=(\S+)")
DENIAL_LIMIT = 200


def redact(text: str, limit: int = DENIAL_LIMIT) -> str:
    """One line for a record or a PR: secrets masked first, then whitespace folded, then cut. Cutting alone is not
    redaction: a token's first characters would survive it."""
    text = SECRET_ASSIGNMENT.sub(lambda m: f"{m.group(1)}=***", str(text))
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("***", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# A denied command is described only in this module's own words: a program name from this fixed list (and only for
# the line's first word, which the shell always runs), counts, and the shell features found outside quotes. No word
# of the command itself is ever copied, so nothing in it (a password, a token, a path) can appear (GPT Sol's
# reviews of #10).
KNOWN_PROGRAMS = {
    "python", "python3", "pytest", "pip", "pip3", "uv", "node", "npm", "npx", "bash", "sh", "make", "git", "gh",
    "cat", "cd", "ls", "mkdir", "rm", "cp", "mv", "touch", "echo", "printf", "head", "tail", "grep", "rg", "sed",
    "awk", "find", "xargs", "wc", "sort", "diff", "tee", "env", "timeout", "curl", "wget", "jq", "chmod", "test",
}


def _shell_features(line: str) -> dict | None:
    """Counts of shell syntax outside quotes, or None if the quoting doesn't balance. Never returns command text."""
    quote, i, n = None, 0, len(line)
    found = {"&&": 0, "||": 0, "|": 0, ";": 0, "redirect": 0, "heredoc": 0, "substitution": 0}
    while i < n:
        c = line[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = None
            elif quote == '"' and line.startswith("$(", i):
                found["substitution"] += 1
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if c in "'\"":
            quote = c
        elif line.startswith("&&", i) or line.startswith("||", i):
            found[line[i:i + 2]] += 1
            i += 1
        elif line.startswith("<<<", i):
            found["redirect"] += 1
            i += 2
        elif line.startswith("<<", i):
            found["heredoc"] += 1
            i += 1
        elif c == "|":
            found["|"] += 1
        elif c == ";":
            found[";"] += 1
        elif c in "<>":
            found["redirect"] += 1
            if line.startswith(">>", i) or line.startswith(">&", i):
                i += 1
        elif line.startswith("$(", i) or c == "`":
            found["substitution"] += 1
        i += 1
    return None if quote else found


def safe_command(text: str, limit: int = DENIAL_LIMIT) -> str:
    """A denied command as diagnostics, value-free by construction: only the module's own words. For example
    `mkdir -p /tmp/s && cat > /tmp/s/x.py <<'EOF'` -> `mkdir … — 2 commands (&&); redirect; heredoc`. The program
    is named only when the line's first word (after any NAME=value) is in KNOWN_PROGRAMS, else "a command"; a line
    whose quoting doesn't balance says so and nothing else."""
    import shlex
    lines = str(text).splitlines() or [""]
    more = len(lines) - 1
    tail = f" (+{more} more line{'s' if more != 1 else ''})" if more else ""
    features = _shell_features(lines[0])
    if features is None:
        return "a command (not described: its quoting could not be parsed)" + tail
    try:
        words = shlex.split(lines[0], posix=True, comments=False)
    except ValueError:
        return "a command (not described: its quoting could not be parsed)" + tail
    k = 0
    while k < len(words) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[k]):
        k += 1
    first = words[k].rsplit("/", 1)[-1] if k < len(words) else ""
    name = f"{first} …" if first in KNOWN_PROGRAMS else ("a command" if words else "an empty command")
    joins = [op for op in ("&&", "||", ";") if features[op]]
    commands = 1 + sum(features[op] for op in ("&&", "||", ";", "|"))
    parts = [f"{commands} command{'s' if commands != 1 else ''}" + (f" ({', '.join(joins)})" if joins else "")]
    if features["|"]:
        parts.append("pipe")
    if k:
        parts.append("environment setting")
    for key, label in (("redirect", "redirect"), ("heredoc", "heredoc"), ("substitution", "command substitution")):
        if features[key]:
            parts.append(label)
    return (name + " — " + "; ".join(parts) + tail)[:limit]


def denials_from(data: dict) -> list[dict]:
    """The CLI result's `permission_denials` as [{"tool", "command"}], redacted. Missing or malformed: []."""
    out = []
    raw = data.get("permission_denials")
    if not isinstance(raw, list):
        return out
    for d in raw:
        if not isinstance(d, dict):
            continue
        tool = str(d.get("tool_name") or d.get("tool") or "?")
        inp = d.get("tool_input") if isinstance(d.get("tool_input"), dict) else {}
        what = inp.get("command") or inp.get("file_path") or inp.get("pattern") or ""
        out.append({"tool": redact(tool, 40), "command": safe_command(what)})
    return out


class CLIError(RuntimeError):
    """The CLI reported an error; `denials` keeps what its sandbox refused before it stopped."""

    def __init__(self, message: str, denials: list[dict] | None = None):
        super().__init__(message)
        self.denials = denials or []


def parse_output(stdout: str) -> Completion:
    """Read the CLI's JSON result; prefer the schema-validated object when present. Denials are read first, so a
    run that ends in an error still reports them."""
    data = json.loads(stdout)
    denials = denials_from(data) if isinstance(data, dict) else []
    if data.get("is_error"):
        raise CLIError(f"Claude Code reported an error ({data.get('subtype', 'unknown')}): "
                       f"{redact(data.get('result') or data.get('errors') or '', 400)}", denials)
    structured = data.get("structured_output")
    text = json.dumps(structured) if isinstance(structured, dict) else str(data.get("result", ""))
    usage = data.get("usage") or {}
    tokens_in = sum(int(usage.get(k, 0) or 0) for k in
                    ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return Completion(text, tokens_in, int(usage.get("output_tokens", 0) or 0), denials)


def describe(name: str, args: dict, work_dir: Path) -> str | None:
    """One line for the live progress comment, e.g. 'Read plans/live-test.md'. None for steps not worth showing."""
    def rel(path: str) -> str:
        try:
            return str(Path(path).resolve().relative_to(work_dir.resolve()))
        except (ValueError, OSError):
            return path
    if name in ("Read", "Edit", "Write"):
        return f"{name} `{rel(args.get('file_path', '?'))}`"
    if name == "Grep":
        return f"Search for `{str(args.get('pattern', ''))[:60]}`"
    if name == "Glob":
        return f"List `{str(args.get('pattern', ''))[:60]}`"
    if name == "Bash":
        return f"Run `{' '.join(str(args.get('command', '')).split())[:100]}`"
    if name == "WebSearch":
        return f"Search the web for `{str(args.get('query', ''))[:80]}`"
    if name == "StructuredOutput":
        return "Write the final answer"
    return f"{name}"


def stream(cmd: list[str], prompt: str, cwd: Path, env: dict, timeout: float, on_step=None, token: str = "",
           nonce: str = "") -> dict:
    """Run the CLI with stream-json output; report each tool call to on_step; return the final result event. The login
    is removed from each raw line first, so progress, errors and the answer can't carry it, or a cut-off part of it."""
    def clean(text: str) -> str:
        return text.replace(token, "[redacted]") if token else text
    calls: dict[str, str] = {}
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            cwd=cwd, env=env, start_new_session=True)
    timer = threading.Timer(timeout, kill_tree, [proc])
    timer.start()
    result, stderr = None, []
    reader = threading.Thread(target=lambda: stderr.append(clean(proc.stderr.read())), daemon=True)
    reader.start()
    try:
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass                         # the CLI exited early: its stderr (reported below) says why
        for line in proc.stdout:
            try:
                ev = json.loads(clean(line))
            except json.JSONDecodeError:
                continue
            if nonce:
                check_guarded(ev, calls, nonce)
            if ev.get("type") == "assistant" and on_step:
                for block in ev.get("message", {}).get("content", []):
                    if block.get("type") == "tool_use":
                        text = describe(block.get("name", ""), block.get("input") or {}, cwd)
                        if text:
                            try:
                                on_step(text)
                            except Exception:  # noqa: BLE001 - progress is cosmetic; never break the run
                                pass
            elif ev.get("type") == "result":
                result = ev
        proc.wait()
        reader.join(timeout=5)
    except IsolationError:
        kill_tree(proc)
        proc.wait()
        raise
    finally:
        timer.cancel()
    if result is None:
        why = "timed out" if proc.returncode in (-9, 137) else f"exited with {proc.returncode}"
        raise RuntimeError(f"Claude Code {why} without a result: {''.join(stderr)[-400:]}")
    return result


class ClaudeCodeProvider(Provider):
    """config is read from the harness root (main); the agent works in work_dir (the PR checkout, by default the same)."""

    def __init__(self, reviewer: dict, run=subprocess.run, cwd: Path = ROOT, mode: str = "review",
                 work_dir: Path | None = None, schema: dict | None = None):
        self.model = reviewer["model"]
        if not os.environ.get(reviewer["secret"]):
            raise RuntimeError(f"environment variable {reviewer['secret']} is not set")
        if run is subprocess.run and not shutil.which("claude"):
            raise RuntimeError("the Claude Code CLI ('claude') is not installed")
        cfg = load_config(cwd)
        limits = cfg["limits"]
        prefix = "respond_" if mode == "respond" else ""
        self.max_turns = limits.get(f"{prefix}max_agent_turns", limits.get("max_agent_turns", 40))
        self.timeout = 60 * limits.get(f"{prefix}agent_timeout_minutes", limits.get("agent_timeout_minutes", 25))
        self.schema = schema or json.loads(schema_path(cwd, cfg).read_text())
        self.protected = protected_paths(cfg)
        self.extra_env = agent_env_extra(cfg)
        self.run, self.cwd, self.secret, self.mode = run, Path(work_dir or cwd), reviewer["secret"], mode
        self.on_step = None          # set to a callable to receive one line per tool call (live progress)
        self.deadline = None         # one time budget for the run, shared by the retry (PROJ-2026-10-26-2-F2)
        self.denials = []            # every denial in this run, failed attempts included (B6)

    def complete(self, system: str, messages: list[dict], max_output_tokens: int) -> Completion:
        try:
            c = self._complete(system, messages, max_output_tokens)
        except CLIError as e:
            self.denials += e.denials
            raise
        self.denials += c.denials
        return c

    def _complete(self, system: str, messages: list[dict], max_output_tokens: int) -> Completion:
        retry = self.deadline is not None
        if not retry:
            self.deadline = time.monotonic() + self.timeout
        budget = self.deadline - time.monotonic()
        if retry and budget < MIN_ATTEMPT_SECONDS:
            raise RuntimeError(f"Claude Code has used its {self.timeout // 60}-minute budget for this run (shared "
                               "by the retry); no time is left for another attempt.")
        check_managed_settings()
        read_only = git_dirs(self.cwd)
        env = agent_env(self.secret, extra=self.extra_env)
        token, nonce = env[self.secret], f"[harness sandbox check {secrets.token_hex(8)}]"
        # Not in the sandbox's own temp folder, which commands can write to.
        guard_dir = Path(tempfile.mkdtemp(prefix="claude-guard-", dir=os.environ.get("RUNNER_TEMP")))
        env["CLAUDE_CODE_SHELL_PREFIX"] = str(write_guard(guard_dir, nonce, self.secret, read_only))
        # A background command's result doesn't show the guard's mark. Without the background, a long test run needs more
        # than the CLI's usual two minutes.
        env.update(CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1", BASH_DEFAULT_TIMEOUT_MS="900000",
                   BASH_MAX_TIMEOUT_MS=str(int(self.timeout * 1000)))
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write(system + command_hint(self.mode, self.extra_env))
            system_file = fh.name
        cmd = build_command(self.model, system_file, self.schema, self.max_turns, self.mode, self.protected,
                            self.extra_env, read_only)
        try:
            if self.run is subprocess.run:          # the real CLI: stream, so progress can be shown live
                i = cmd.index("--output-format")
                cmd[i + 1: i + 2] = ["stream-json", "--verbose"]
                return parse_output(json.dumps(stream(cmd, flatten(messages), self.cwd, env, budget,
                                                      self.on_step, token, nonce)))
            proc = self.run(cmd, input=flatten(messages), capture_output=True, text=True, cwd=self.cwd,
                            timeout=budget, env=env)
        finally:
            os.unlink(system_file)
            shutil.rmtree(guard_dir, ignore_errors=True)
        out, err = (text.replace(token, "[redacted]") for text in (proc.stdout, proc.stderr or ""))
        if proc.returncode != 0 and not out.strip().startswith("{"):
            raise RuntimeError(f"Claude Code exited with {proc.returncode}: {(err or out)[-400:]}")
        return parse_output(out)
