"""OpenAI Codex CLI (`codex exec`) on a ChatGPT subscription login, for reviewers from outside Anthropic.

The login is the `auth.json` that `codex login` writes (ChatGPT sign-in, file-based credential store), kept in the
repo secret named by the reviewer's `secret` (CODEX_AUTH_JSON). Each run seeds it into a private CODEX_HOME. Codex
refreshes the tokens in place about every 8 days; when the file changes, the adapter writes the new version to
$CODEX_AUTH_OUT and the workflow saves it back to the secret, so the next run starts from the fresh tokens.
OpenAI documents this as an advanced path for trusted private repos ("CI/CD auth", developers.openai.com/codex/auth/
ci-cd-auth, which redirects to learn.chatgpt.com/docs/auth/ci-cd-auth; also "Non-interactive mode": seed auth.json from
secure storage, let Codex refresh it on the runner, persist the updated file between runs).

The reviewer works in a disposable copy of the checkout, in Codex's sandbox with the network off: it
can read files and run the tests (which need a writable temp folder), and anything it writes is thrown away with the
copy. It never asks for approval. It does not load AGENTS.md project docs (a PR could otherwise instruct its own
reviewer) or the checkout's `.codex/` settings (which could start commands outside the sandbox), and its web search is limited to OpenAI's cached index (no live page visits), matching the Claude
reviewer's search-but-no-fetch rule in REVIEW.md. Its environment holds no GitHub token, Claude token or API key; the workflow also
keeps those out of the review step and removes the git credential before it (sandboxed commands can read most files the
runner user can). The exception is the login itself: a permission profile (`sandbox_config`) denies it to them, so a PR's
tests can't read it and have it quoted in the posted review. A direct call denies all of CODEX_HOME, and a refreshed login
left by an earlier attempt. In the workflows the login sits at a fixed path ($CODEX_LOGIN_DIR); there the profile, and the
machine's own Codex rules, deny exactly auth.json and the saved/ folder, and the rest of CODEX_HOME (config, logs) stays
readable. The machine's rules hold even if a ChatGPT workspace's rules replace the profile.
Every run checks that, first with a placeholder and then with the real login, before any PR command can start, and
stops if it can't confirm it.
As the author (mode "respond", `/respond` on Codex-built PRs) it instead edits the PR's checkout in place, with no
web search; .git stays read-only in the sandbox, so it cannot commit, and respond.py undoes edits to the review
machinery. Its final answer is bound to the review schema with
--output-schema; the harness validates it again afterwards.
"""

import contextlib
import copy
import re
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from ..config import ROOT, agent_env_extra, load_config, schema_path
from .base import Completion, Provider
from .claude_code import flatten, kill_tree

PASS_ENV = ("PATH", "LANG", "LC_ALL", "TMPDIR", "CI", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
            "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
KEEP = {"type", "properties", "required", "additionalProperties", "items", "enum", "description"}
TEST_HINT = ("You are working in a disposable copy of the repository with no network. You may run the tests "
             "(`python -m pytest -q`, or a single file) and git commands to check findings. Anything you write is "
             "thrown away and does not count: do not edit files to fix problems, report them as findings.")
AUTH_FAILURE = re.compile(r"\b401\b|unauthori[sz]ed|refresh[ _]token|not logged in|log in again|sign in again", re.I)
PROFILE = "harness"               # the permission profile written to config.toml (sandbox_config)
SANDBOX_CHECK_SECONDS = 60
# Prints one word per file: the readable control file first, then each protected file. Only a permission error counts as
# HIDDEN, so a missing file or a broken `cat` can't pass for a working sandbox.
SANDBOX_CHECK = """for f in "$@"; do
  if e=$(LC_ALL=C cat "$f" 2>&1 >/dev/null); then echo READABLE
  else case "$e" in *"Permission denied"*) echo HIDDEN;; *) echo UNCLEAR;; esac; fi
done"""
# What the CLI reports when an administrator's rules replace the profile it was asked to use.
PROFILE_REPLACED = re.compile(r"disallowed by requirements", re.I)
MIN_ATTEMPT_SECONDS = 60          # a retry with less time than this would only time out
RESPOND_HINT = ("You are working in the pull request's checkout with no network. Edit files to apply the fixes you "
                "accept and run the tests. You cannot commit or push (.git is read-only), and edits to the review "
                "machinery are undone; the workflow commits your changes and opens the pull request.")
LIMIT_FAILURE = re.compile(r"usage limit|rate limit|\b429\b|quota", re.I)
# The model ran out of output tokens for one response (reasoning included) before the final answer. Codex has no
# setting the harness passes for this, so the provider retries once with less reasoning (LOWER_EFFORT).
OUTPUT_CAP = re.compile(r"max_output_tokens|max output tokens", re.I)
LOWER_EFFORT = {"xhigh": "high", "high": "medium", "medium": "low"}
# The CLI refuses one input longer than this many characters (agentic-harness-notes run 46774907452: 1,109,990 chars
# against 1,048,576). It counts characters, not tokens, so the token budget in limits.max_input_tokens can't bound it.
MAX_INPUT_CHARS = 1_048_576


def render_prompt(system: str, messages: list[dict], mode: str = "review") -> str:
    """The exact text sent to the CLI on stdin: instructions, the mode's hint, then the (flattened) conversation."""
    hint = TEST_HINT if mode == "review" else RESPOND_HINT
    return f"# Instructions\n\n{system}\n\n{hint}\n\n# Task\n\n{flatten(messages)}"


class InputTooLargeError(RuntimeError):
    """The request is over the CLI's input limit; Codex was not called."""


class OutputCapError(RuntimeError):
    """Codex stopped at the model's per-response output cap without a final answer."""


# ---- schema: Codex binds the final answer with OpenAI structured outputs, which need a strict schema ------------------

def strict_schema(schema: dict) -> dict:
    """Every property required (optional ones made nullable), refs inlined, only widely supported keywords kept.

    The harness's own validator still applies the full schema (patterns, lengths, ranges) after nulls are dropped.
    """
    defs = schema.get("$defs", {})

    def walk(node: dict) -> dict:
        if "$ref" in node:
            node = defs[node["$ref"].split("/")[-1]]
        node = copy.deepcopy(node)
        if "const" in node:
            node["enum"] = [node.pop("const")]
            node.setdefault("type", "integer" if isinstance(node["enum"][0], int) else "string")
        out = {k: v for k, v in node.items() if k in KEEP}
        if "enum" in out and "type" not in out:
            out["type"] = "string"
        if out.get("type") == "object" or "properties" in out:
            props = {k: walk(v) for k, v in node.get("properties", {}).items()}
            required = set(node.get("required", []))
            for k, v in props.items():
                if k not in required:                       # optional -> required but may be null
                    v["type"] = [v["type"], "null"] if isinstance(v.get("type"), str) else v.get("type")
                    if "enum" in v:
                        v["enum"] = v["enum"] + [None]
            out.update(type="object", properties=props, required=list(props), additionalProperties=False)
        if "items" in out:
            out["items"] = walk(node["items"])
        return out

    return walk(schema)


def strip_nulls(value):
    """Drop keys whose value is null (the strict schema's stand-in for 'absent')."""
    if isinstance(value, dict):
        return {k: strip_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [strip_nulls(v) for v in value]
    return value


# ---- login file --------------------------------------------------------------------------------------------------------

def secrets_in(auth: dict) -> list[str]:
    """Every long string in auth.json (access, refresh and id tokens, account ids), for scrubbing output."""
    found = []

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str) and len(v) >= 20:
            found.append(v)
    walk(auth)
    return sorted(set(found), key=len, reverse=True)


def scrub(text: str, secrets: list[str]) -> str:
    for s in secrets:
        text = text.replace(s, "[redacted]")
    return text


def explain(messages: list[str], stderr: str, returncode, timed_out: bool = False, failed: list[str] | None = None) -> str:
    """One readable line for the failure comment on the PR. The diagnosis comes from the last turn.failed message
    (or, without one, the last error event): earlier error events are often transient reconnects ("rate limit,
    reconnecting") and must not label a later, different failure. stderr is detail only, never matched."""
    detail = " ".join(messages[-3:] + [stderr[-300:]]).strip()[:400]
    if timed_out:
        return f"Codex timed out without a final answer. Detail: {detail}"
    events = (failed or messages or [""])[-1]
    if AUTH_FAILURE.search(events):
        return ("Codex could not use the saved ChatGPT login (expired, revoked or rotated by another run). Re-seed "
                "it: run `codex login` on a computer and save ~/.codex/auth.json as the CODEX_AUTH_JSON secret. "
                f"Detail: {detail}")
    if LIMIT_FAILURE.search(events):
        return ("The ChatGPT plan's Codex usage limit was reached; try again after it resets (`/status` in the "
                f"Codex CLI shows when). Detail: {detail}")
    if OUTPUT_CAP.search(events):
        return ("Codex reached the model's output cap for one response before its final answer (long reasoning on a "
                "large diff). Lower the reviewer's `reasoning_effort`, or review a smaller change, e.g. with "
                f"`/review fable`. Detail: {detail}")
    return f"Codex exited with {returncode} without a final answer. Detail: {detail}"


# ---- running -----------------------------------------------------------------------------------------------------------

def describe(item: dict) -> str | None:
    kind = item.get("type")
    if kind == "command_execution":
        return f"Run `{' '.join(str(item.get('command', '')).split())[:100]}`"
    if kind == "web_search":                 # the query is shown so REVIEW.md rule 8 can be checked afterwards
        query = " ".join(str(item.get("query") or "").split())[:80]
        return f"Search the web for `{query}`" if query else "Search the web"
    if kind == "mcp_tool_call":
        return f"Tool `{item.get('tool', '?')}`"
    if kind == "file_change":
        return "Edit files in the disposable copy (discarded)"
    return None


def build_command(binary: str, model: str, effort: str | None, schema_file: str, last_file: str, work_dir: str,
                  mode: str = "review") -> list[str]:
    """review: cached web search, works in a disposable copy. respond (the author): no web search, edits the PR
    checkout in place. The sandbox comes from config.toml (sandbox_config); a `-s` flag here would replace it with a
    mode that lets commands read the login."""
    if mode not in ("review", "respond"):
        raise ValueError(f"unknown mode {mode!r}")
    cmd = [binary, "exec", "--json", "--ephemeral",
           "-m", model,
           "-c", f"default_permissions=\"{PROFILE}\"",
           "-C", work_dir,
           "--output-schema", schema_file,
           "-o", last_file,
           "-c", "approval_policy=\"never\"",
           "-c", "cli_auth_credentials_store=\"file\"",
           "-c", "project_doc_max_bytes=0",            # ignore AGENTS.md in the reviewed tree: a PR can't brief its reviewer
           "-c", "web_search=\"cached\"" if mode == "review" else "web_search=\"disabled\""]
    if effort:
        cmd += ["-c", f"model_reasoning_effort=\"{effort}\""]
    return cmd + ["-"]                                   # the prompt comes on stdin


def sandbox_config(denied: tuple[Path | str, ...], work: Path, tmp: Path) -> str:
    """config.toml for a run. Commands the model starts may read the disk except the denied paths, write only
    the work folder, tmp and /tmp (as in Codex's workspace-write mode), and have no network. Their HOME is an
    empty folder in tmp, because Codex's own is hidden from them; Codex itself keeps the real one."""
    rules = {":root": "read", "/tmp": "write"}
    rules.update({str(Path(d).resolve()): "write" for d in (work, tmp)})
    rules[str(work.resolve() / ".git")] = "read"               # no commits, and no hooks for git to run later
    rules.update({str(Path(d).resolve()): "deny" for d in denied})
    lines = ['cli_auth_credentials_store = "file"', f'default_permissions = "{PROFILE}"', "",
             f"[permissions.{PROFILE}.filesystem]"]
    lines += [f"{json.dumps(path, ensure_ascii=False)} = \"{access}\"" for path, access in rules.items()]
    return "\n".join([*lines, "", f"[permissions.{PROFILE}.network]", "enabled = false", "",
                      # Codex must not load .codex/ from the checkout: a PR's own config could turn the network on, or
                      # start an MCP server, which runs outside the sandbox and can read the login.
                      f"[projects.{json.dumps(str(work.resolve()), ensure_ascii=False)}]", 'trust_level = "untrusted"', "",
                      "[shell_environment_policy.set]", f"HOME = {json.dumps(str(tmp.resolve() / 'home'), ensure_ascii=False)}", ""])


@contextlib.contextmanager
def private_home(login_dir: str | None, parent: str | None):
    """A new CODEX_HOME, deleted afterwards. Under login_dir its path is fixed, because the machine's rules name the login
    file by its exact path: Codex runs helpers of its own from the same folder, so those rules can't deny all of it."""
    if not login_dir:
        with tempfile.TemporaryDirectory(prefix="codex-home-", dir=parent) as d:
            yield d
        return
    home = Path(login_dir) / "home"
    remove_tree(home)                                # left by an attempt whose clean-up failed
    home.mkdir(mode=0o700)
    try:
        yield str(home)
    finally:
        (home / "auth.json").unlink(missing_ok=True)
        remove_tree(home)


def remove_tree(path: Path) -> None:
    """Codex's background work can still be adding files just after it exits, so try a few times."""
    for _ in range(10):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(0.2)


def codex_env(home: Path, tmp: Path, environ=os.environ, extra: dict | None = None) -> dict:
    """Only what the CLI needs, plus the project's agent_env settings. No GitHub token, Claude token, API key, or
    the login secret itself."""
    env = {k: environ[k] for k in PASS_ENV if k in environ and k != "TMPDIR"}
    env.update(extra or {})
    env.update(HOME=str(home), CODEX_HOME=str(home), TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE="1")
    return env


def make_workspace(src: Path, parent: Path) -> Path:
    """A throwaway copy of the checkout for the reviewer to work (and run tests) in, without git credentials."""
    dst = parent / "work"
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    if (dst / ".git").is_dir():
        subprocess.run(["git", "-C", str(dst), "config", "--local", "--unset-all", "http.https://github.com/.extraheader"],
                       capture_output=True)
    return dst


class CodexProvider(Provider):
    max_input_chars = MAX_INPUT_CHARS

    def request_chars(self, system: str, messages: list[dict]) -> int:
        return len(render_prompt(system, messages, self.mode))

    def __init__(self, reviewer: dict, cwd: Path = ROOT, work_dir: Path | None = None, binary: str = "codex",
                 environ=os.environ, mode: str = "review", schema: dict | None = None):
        """reviewer: a reviewer or author entry of review/config.yaml. mode "respond" makes it the author."""
        self.model, self.effort = reviewer["model"], reviewer.get("reasoning_effort")
        raw = environ.get(reviewer["secret"], "").strip()
        if not raw:
            raise RuntimeError(f"environment variable {reviewer['secret']} is not set (the saved Codex login)")
        try:
            self.auth = json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError(f"{reviewer['secret']} is not valid JSON: save the whole ~/.codex/auth.json file") from None
        if shutil.which(binary) is None:
            raise RuntimeError(f"the Codex CLI ({binary!r}) is not installed")
        cfg = load_config(cwd)
        limits = cfg["limits"]                 # Codex has no turn cap, so time is its only bound
        # A budget for the whole run, shared by the harness's retry: two full attempts plus setup could run past
        # the job limit and cancel the step that saves a refreshed login (PR87-4-F3).
        key = "respond_codex_timeout_minutes" if mode == "respond" else "codex_timeout_minutes"
        self.timeout = 60 * limits.get(key, limits.get("agent_timeout_minutes", 25))
        self.deadline, self.mode = None, mode
        build_command("x", "m", None, "s", "o", "w", mode)        # rejects an unknown mode early
        self.schema = schema or json.loads(schema_path(cwd, cfg).read_text())
        self.extra_env = agent_env_extra(cfg)
        self.binary, self.cwd, self.environ = binary, Path(work_dir or cwd), environ
        self.out_path = environ.get("CODEX_AUTH_OUT")
        self.login_dir = environ.get("CODEX_LOGIN_DIR")          # denied to sandboxed commands machine-wide (workflows)
        self.on_step = None

    def complete(self, system: str, messages: list[dict], max_output_tokens: int) -> Completion:
        """max_output_tokens is not used: the Codex CLI takes no per-run output limit. When the model hits its own
        cap, retry once with one step less reasoning effort (the lower effort is kept for later calls in this run),
        within the same time budget."""
        try:
            return self._attempt(system, messages, self.effort)
        except OutputCapError:
            lower = LOWER_EFFORT.get(self.effort or "")
            if not lower:
                raise
            self.effort = lower
            if self.on_step:
                try:
                    self.on_step(f"Output cap reached; retry with reasoning effort `{lower}`")
                except Exception:  # noqa: BLE001 - progress is cosmetic
                    pass
            return self._attempt(system, messages, lower)

    def _attempt(self, system: str, messages: list[dict], effort: str | None) -> Completion:
        prompt = render_prompt(system, messages, self.mode)
        if len(prompt) > MAX_INPUT_CHARS:            # fail before the CLI (and the run's time budget) is spent
            raise InputTooLargeError(
                f"The request to Codex is {len(prompt):,} characters, over its {MAX_INPUT_CHARS:,}-character input "
                "limit, so Codex was not called. Review a smaller scope (fewer areas, or a smaller pull request).")
        retry = self.deadline is not None
        if not retry:
            self.deadline = time.monotonic() + self.timeout
        least = MIN_ATTEMPT_SECONDS if retry else 0
        self._time_left(least)
        seeded_secrets = secrets_in(self.auth)
        # Codex declines to set up its helpers under /tmp, so use the runner's temp folder when there is one.
        with private_home(self.login_dir, self.environ.get("RUNNER_TEMP")) as home_dir, \
                tempfile.TemporaryDirectory(prefix="codex-work-", dir=self.environ.get("RUNNER_TEMP")) as work_parent:
            home = Path(home_dir)
            seeded = json.dumps(self.auth, indent=2)
            auth_file = home / "auth.json"
            auth_file.write_text("placeholder")          # the real login only once the sandbox is shown to hide it
            auth_file.chmod(0o600)
            schema_file, last_file = home / "schema.json", home / "last.json"
            schema_file.write_text(json.dumps(strict_schema(self.schema)))
            if self.mode == "review":
                work = make_workspace(self.cwd, Path(work_parent))
            else:                                    # the author edits the real checkout
                work = self.cwd
            tmp = Path(work_parent) / "tmp"          # outside the checkout, so a PR can't put anything in it
            (tmp / "home").mkdir(parents=True)
            env = codex_env(home, tmp, self.environ, self.extra_env)
            # An earlier attempt in this run may have left a refreshed login for the workflow to save.
            secret_files = tuple(f for f in (self.out_path,) if f and Path(f).exists())
            # All of CODEX_HOME, or the exact paths the machine's rules deny: the sandbox can't start with one inside the
            # other.
            denied = (auth_file, Path(self.login_dir) / "saved") if self.login_dir else (home, *secret_files)
            (home / "config.toml").write_text(sandbox_config(denied, work, tmp))
            protected = (str(auth_file), *secret_files)
            self._check_login_is_hidden(protected, env, work, tmp, seeded_secrets)
            if self.login_dir:
                self._check_machine_rule(auth_file, env, work, tmp, Path(work_parent) / "rule-home")
            auth_file.write_text(seeded)

            def current_secrets() -> list[str]:
                """Seeded tokens plus any Codex has refreshed during the run."""
                try:
                    now = secrets_in(json.loads(auth_file.read_text()))
                except (OSError, json.JSONDecodeError):
                    now = []
                return sorted(set(seeded_secrets) | set(now), key=len, reverse=True)

            try:
                # Again with the real login: a ChatGPT workspace's own rules load only with it, and could replace the
                # profile. Only the harness's fixed command runs here, never the PR's.
                self._check_login_is_hidden(protected, env, work, tmp, current_secrets())
                result = self._run(build_command(self.binary, self.model, effort, str(schema_file),
                                                 str(last_file), str(work), self.mode),
                                   prompt, env, current_secrets, work, self._time_left(least))
            finally:
                note = self._save_refreshed(auth_file, seeded)
            secrets = current_secrets()
            text = last_file.read_text().strip() if last_file.exists() else ""
            if result.get("profile_replaced"):
                text = ""                            # never use an answer from a session without the harness's profile
        if not text:
            message = scrub(explain(result["errors"], result["stderr"], result["returncode"],
                                    result["timed_out"], result["failed"]) + note, secrets)
            events = (result["failed"] or result["errors"] or [""])[-1]
            capped = not result["timed_out"] and OUTPUT_CAP.search(events)
            raise (OutputCapError if capped else RuntimeError)(message)
        try:
            text = json.dumps(strip_nulls(json.loads(text)))
        except json.JSONDecodeError:
            pass                                          # let the harness report it and retry
        return Completion(scrub(text, secrets), result["input_tokens"], result["output_tokens"])

    def _time_left(self, least: float = 0) -> float:
        """Seconds left in the run's shared budget (sandbox checks count too); an error when that is under `least`."""
        left = self.deadline - time.monotonic()
        if left <= 0 or left < least:
            raise RuntimeError(f"Codex has used its {self.timeout // 60}-minute budget for this review "
                               "(codex_timeout_minutes, shared by the sandbox checks and the retry); no time is left "
                               "for another attempt.")
        return left

    def _check_machine_rule(self, auth_file: Path, env: dict, work: Path, tmp: Path, rule_home: Path) -> None:
        """The workflows also deny the login's paths in the machine's own Codex rules, which hold whatever profile the
        session ends up with. Show that from a second CODEX_HOME whose config has no deny rule and doesn't define the
        harness's profile: if the CLI swaps the profile asked for here, the harness's own can't be what hides the files. A
        file next to the login must stay readable, so the denial is of those exact paths."""
        rule_home.mkdir(mode=0o700)
        (rule_home / "config.toml").write_text(f"[projects.{json.dumps(str(work.resolve()), ensure_ascii=False)}]\n"
                                               'trust_level = "untrusted"\n')
        saved = Path(self.login_dir) / "saved" / "sandbox-probe"
        saved.parent.mkdir(mode=0o700, exist_ok=True)
        saved.write_text("placeholder")
        try:
            self._check_login_is_hidden((str(auth_file), str(saved)), {**env, "HOME": str(rule_home), "CODEX_HOME": str(rule_home)},
                                        work, auth_file.parent, [], profile=":workspace")
        finally:
            saved.unlink()

    def _check_login_is_hidden(self, files: tuple[str, ...], env: dict, work: Path, control_dir: Path,
                               secrets: list[str], profile: str = PROFILE) -> None:
        """Try to read each file from inside the sandbox, in the same folder and under the same rules as `codex exec`
        (the administrator's included). Go on only with positive evidence: the check ran to the end, it could read a control file, and every
        protected file gave a permission error."""
        control = control_dir / "sandbox-control"
        control.write_text("readable")
        cmd = [self.binary, "sandbox", "-P", profile, "--include-managed-config", "--",
               "sh", "-c", SANDBOX_CHECK, "sh", str(control), *files]
        limit = min(SANDBOX_CHECK_SECONDS, self._time_left())
        try:
            r = subprocess.run(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=limit)
            seen, detail = r.stdout.split(), scrub(r.stderr.strip(), secrets)[-300:]
            finished = r.returncode == 0
        except subprocess.TimeoutExpired:
            seen, detail, finished = [], f"No answer in {limit:.0f} seconds.", False
        control.unlink()
        if "READABLE" in seen[1:]:
            raise RuntimeError("Codex was not started: commands in its sandbox could read the ChatGPT login, so a pull "
                               "request's tests could too. An administrator's Codex rules may have replaced the "
                               "harness's sandbox profile.")
        if not finished or seen != ["READABLE"] + ["HIDDEN"] * len(files):
            raise RuntimeError("Codex was not started: could not confirm that its sandbox hides the ChatGPT login. The "
                               "sandbox may be unable to start here, or this Codex CLI is too old for permission "
                               f"profiles. {detail}".strip())

    def _save_refreshed(self, auth_file: Path, seeded: str) -> str:
        """If Codex refreshed the login, hand the new file to the workflow (and use it for a retry in this run).
        Returns a note for the failure message ("" normally). A file cut off mid-write (the timeout killed Codex while
        it was saving a refresh) is left alone, so the real failure is still the one reported."""
        try:
            now = auth_file.read_text()
            parsed = json.loads(now) if now.strip() else None
        except OSError:
            return ""
        except json.JSONDecodeError:
            return (" The login file was left half-written, so it was not saved back; if the next run reports an "
                    "expired login, re-seed CODEX_AUTH_JSON.")
        if parsed is not None and parsed != json.loads(seeded):
            self.auth = parsed
            if self.out_path:
                Path(self.out_path).write_text(now)
                os.chmod(self.out_path, 0o600)
        return ""

    def _run(self, cmd: list[str], prompt: str, env: dict, current_secrets, cwd: Path, budget: float) -> dict:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=cwd, env=env, start_new_session=True)
        killed = threading.Event()

        def on_timeout():
            killed.set()                         # set before the kill, so the result never races the timer thread
            kill_tree(proc)
        timer = threading.Timer(budget, on_timeout)
        timer.start()
        stderr: list[str] = []
        reader = threading.Thread(target=lambda: stderr.append(proc.stderr.read()), daemon=True)
        reader.start()
        errors, failed, tokens_in, tokens_out, replaced = [], [], 0, 0, False
        try:
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass                     # the CLI exited early (bad flag, broken install): its stderr says why
            for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = ev.get("type")
                if kind == "item.started" and self.on_step:
                    text = describe(ev.get("item") or {})
                    if text:
                        try:
                            self.on_step(scrub(text, current_secrets()))
                        except Exception:  # noqa: BLE001 - progress is cosmetic
                            pass
                elif kind == "item.completed" and (ev.get("item") or {}).get("type") == "error" \
                        and PROFILE_REPLACED.search(str(ev["item"].get("message", ""))):
                    kill_tree(proc)              # a second guard: a command may already have started by now
                    replaced = True
                    failed.append("Codex was stopped: an administrator's rules replaced the harness's sandbox profile, "
                                  "which hides the ChatGPT login from commands.")
                    errors.append(failed[-1])
                    break
                elif kind == "turn.completed":
                    usage = ev.get("usage") or {}
                    tokens_in += int(usage.get("input_tokens", 0) or 0)
                    tokens_out += int(usage.get("output_tokens", 0) or 0)
                elif kind == "turn.failed":
                    failed.append(str((ev.get("error") or {}).get("message", "turn failed")))
                    errors.append(failed[-1])
                elif kind == "error":
                    errors.append(str(ev.get("message", "")))      # often transient ("Reconnecting...")
            proc.wait()
            reader.join(timeout=5)
        finally:
            timed_out = killed.is_set()
            timer.cancel()
        return {"errors": errors, "failed": failed, "stderr": "".join(stderr), "returncode": proc.returncode, "timed_out": timed_out,
                "profile_replaced": replaced,
                "input_tokens": tokens_in, "output_tokens": tokens_out}
