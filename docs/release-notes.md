# Unreleased

## A PR's code can no longer reach the ChatGPT login through Codex (security)

Codex reviewers and authors run a PR's tests in Codex's sandbox. It had no network, but it could read most of the
runner's disk, including the folder that holds the ChatGPT login (`auth.json`). A PR's test could print the login,
and the model's reply could carry it into the posted review; the harness only removed exact copies of the tokens.

Codex also loaded `.codex/config.toml` from the checkout. A PR could add one that starts an MCP server. Codex runs that
command **outside** its sandbox, with the network on and the login readable, so no model reply was needed.

Two separate rules now hide the login, and a refreshed copy waiting to be saved, from sandboxed commands. The harness
runs Codex under its own permission profile instead of `workspace-write` mode. The workflow also denies the same files in
the runner's machine-wide Codex rules (`/etc/codex/requirements.toml`), which hold even if another profile is used. The network stays off, `.git` stays read-only, and the work
copy and temporary folders stay writable. Commands get an empty `HOME` of their own, outside the checkout. The
checkout is marked untrusted, so Codex ignores its `.codex/` settings, hooks and command rules.

Before each run the harness checks this from inside the sandbox, with a placeholder and then with the real login. The
second check matters for ChatGPT Business, Enterprise and Edu workspaces, whose administrators' rules load only with
the login and can replace the harness's profile. A separate
check, from a Codex config that has no block rules at all, shows that the machine-wide rule works by itself. That rule and
its check exist only in the workflows: a direct call to the provider without `CODEX_LOGIN_DIR` has the profile alone.
All of them run only the harness's own command, before any PR command, and count towards the review's time limit. Codex
starts only if the check finished, could read a control file, and got a permission error on every protected file. The
harness also stops Codex, and discards any answer, if Codex reports that its profile was replaced.

- **Who is affected:** every project with a Codex reviewer or author, until it moves its pin.
- **What a project changes:** only the pin: the SHA after `uses: …@` and `harness-ref`, in each caller. A project that
  relies on its own `.codex/` settings during reviews loses them there.
- **New way to fail:** if the sandbox can't start, or the Codex CLI is too old for permission profiles, the run stops
  with an explanation. It also stops if an administrator's rules don't allow the profile. Before, GPT reviewed without running commands. Tested with Codex CLI 0.164.0 and 0.166.0.
- **Self-hosted runners:** the step needs `sudo`, and leaves its rules file in `/etc/codex`. If different rules are
  already there, the job stops rather than replacing them.
- **How it was tested:** the real CLI, with a synthetic login and a local stand-in for the model. On
  GitHub's Ubuntu 26 runners, with Codex CLI 0.164.0 and 0.166.0, one test command per mode was tried: it couldn't find
  the login, use the network, or write to the git folder or outside the checkout. The run finished, and it stopped when
  namespaces were refused or the machine's Codex rules were missing. A live review on a real login and a workspace with
  administrator rules have not been tried yet.
- **Claude reviewers:** see "Claude runs a PR's code in a sandbox" below.
- **Not fixed here:** the `install` command still runs outside any sandbox on the
  runner that later holds the credentials.

## Harness commands can no longer be shadowed by the checkout (security)

`python -m` puts the current folder ahead of `PYTHONPATH`. The review job runs its harness commands
(`review_harness.run`, `review_harness.post`) from the PR's checkout. So a PR that added a top-level `review_harness/`
folder would have run its own code instead of the pinned harness: the review step holds the reviewer's credential,
and the posting step holds the GitHub token. A stray `json.py` could do the same in the small login-masking scripts.
Both reusable workflows now start every Python command with `python -P`, which removes the implicit
current-directory entry from the import path. Paths set explicitly, such as `PYTHONPATH` (the pinned harness), still
apply. Tests check every call and show a shadow `review_harness/` being ignored.

- **Who is affected:** every project pinned to an earlier commit, until it moves its pin.
- **What a project changes:** the fix is in the reusable workflows, so the SHA after `uses: …@` is what brings it in.
  Update it together with `harness-ref` in each caller: four SHAs for a project that uses both `review.yml` and
  `respond.yml`. A caller that sets `python-version` below 3.11 must raise it too (the default is 3.12); on an older
  Python, `-P` is an unknown option and the job fails rather than running unsafely.
- **Not fixed here:** the `install` command and, for agentic reviewers, the PR's tests still run on the same runner
  that later holds the credentials. Moving them to a job without credentials is a separate design decision.

## Claude runs a PR's code in a sandbox that hides the Claude login, with one open limit (security)

Claude reviewers and authors ran a PR's tests with no sandbox, so test code could read the subscription token and had
network access. A PR's own `.claude/` settings or `.mcp.json` could also start commands, before the model's first turn.

- **Commands** now run in Claude Code's own sandbox: no network, no view of the processes that hold the token, and
  writes only in the checkout and temp folders. The checkout's git folder is read-only, so a PR can't plant a git hook
  for a later workflow step.
- **Settings:** the CLI runs in restricted mode. It ignores the checkout's settings, hooks and MCP servers, and its file
  tools can't read outside the checkout.
- **Guard:** an organization's managed Claude settings outrank the harness's, so a small script runs inside the
  session's real sandbox before every command. It refuses the command if the harness's processes, the runner's network
  or the token are visible, or the git folder is writable. Every command must then show the guard's mark, or
  the CLI's own record that it was rejected or denied before it ran. Each call needs its own ID and result. Otherwise the
  run stops and its answer is discarded. That second part only detects a problem.
- **No background commands:** their results can't show the mark, so they are off. A test run can take 15 minutes by
  default, and up to the whole time budget.
- **Login in output:** the token is removed from progress, errors and answers before anything is shortened or posted.
- **Pinned CLI:** a new `claude-version` workflow input (default 2.1.355) replaces "latest".
- **Ubuntu 26 runners:** Ubuntu's AppArmor profile for bubblewrap blocks a step Claude Code's sandbox needs, so in the
  first check on GitHub's runners every Claude run stopped at its first command. The workflows now unload that profile,
  but only on a GitHub-hosted runner, which is thrown away after the job. On a self-hosted or shared runner they leave it
  alone, because the change would outlive the run and loosen the machine for everything else on it; Claude runs stop
  there if the profile is loaded. When the sandbox can't start, the message says so in fixed words, without the command's
  output.

What a project should know:
- **Who is affected:** every project with a Claude reviewer or author, until it moves its pin.
- **What a project changes:** only the pin: the SHA after `uses: …@` and `harness-ref`, in each caller.
- **Tests without network:** tests that need the internet now fail during Claude reviews and answers. Codex runs
  already work this way.
- **New way to fail:** the workflow installs `bubblewrap` and `socat` when they are missing (`sudo` needed). If the
  sandbox can't start, the checkout's git folder can't be found, or the runner has its own managed settings for the
  sandbox, the run stops.
- **Moving `claude-version`:** first repeat these checks with the new version and a synthetic token, in both modes. Test
  code can't find the token, use the network or write to the git folder. A `.claude/` hook and an `.mcp.json` server in
  the checkout don't start. With the sandbox switched off in managed settings, the guard refuses the command.
- **How it was tested:** Claude Code 2.1.355 with a synthetic token and a local stand-in for the model. On
  GitHub's Ubuntu 26 runners, with the bubblewrap profile unloaded, one test command per mode was tried: it couldn't
  find the token, use the network, or write to the git folder or outside the checkout. The run finished, and it stopped
  when namespaces were refused or bubblewrap was missing. Failing, timed-out, denied, rejected and parallel commands, and
  managed settings (only as a file on the machine), were not tried there. A live review has not been tried yet.
- **Open limit:** settings that an organization delivers through the login can't be read beforehand. If they switch off
  both the sandbox and the guard, commands can run, read the token and use the network before the run stops. Stopping
  can't undo that. The guard also can't tell whether such settings allow certain sites. Closing this needs PR code to
  run where there is no login.
- **Not fixed here:** the `install` command still runs outside any sandbox on the runner that later holds the
  credentials.

## GPT-6.2 Sol: refused with Codex CLI 0.164.0, template back on GPT-6.1 Sol

The template's normal `gpt` reviewer goes back to `gpt-6.1-sol`, the previous known-good model, as the migration
notes below prescribe when the new model can't run. The test fixture and the two tests that checked the model follow.

The evidence is one manual run. On 20 Dec 2026, `codex exec -m gpt-6.2-sol` with Codex CLI 0.164.0 on a ChatGPT
login returned HTTP 400 `model_not_in_accessible_catalog`: "not supported when using Codex with a ChatGPT account".
The #18 template selected `gpt-6.2-sol` for ChatGPT-authenticated reviews (`CODEX_AUTH_JSON`) and installed Codex
CLI 0.164.0 by default. The 20 Dec manual run received the catalog refusal with that version.

**Correction (added after merge).** The error text mentions a ChatGPT account, but the account type is not shown to
be the cause. On 18 Dec 2026 another project's hosted `gpt` review completed with `gpt-6.2-sol` on a ChatGPT login
with Codex CLI 0.166.0. The two observations differ in CLI version, date, login and harness, so the cause of the
refusal is unproven; the CLI version is one candidate. Note that the CLI a review actually installs is the caller's
`codex-version` workflow input (default 0.164.0); `reviewers.gpt.cli_version` in the config records it but does
not select it.

- The 20 Dec refusal does not establish that any consumer's review failed.
- Reasoning effort, CLI pin, secret, budgets and workflows are unchanged. No harness pin needs to move.
- `gpt-astra` (`gpt-6.2-astra`) stays disabled. Its access is untested, and the context validation in the migration
  notes below still applies before enabling it.
- Each environment keeps its own compatibility gate: revisit 6.2 Sol only after a run on the project's own ChatGPT
  login, with the CLI version it will actually install, succeeds. Don't substitute an API key, a paid provider or
  another model to get there.

## Codex input limit: fit the request, flag partial coverage

The Codex CLI refuses a single input over 1,048,576 characters. The harness sizes packs in estimated tokens
(characters/4), so a project pack under the 400,000-token cap could still be about 1.6M characters and fail in
seconds (agentic-harness-notes, 1 Dec: 1,109,990 characters). Projects whose included text passes about 1M characters
were exposed, including any quarterly project review on the `gpt` reviewer.

- Before the first call, `run_review` measures the real request Codex would receive (wrapper, instructions, schema
  and pack) and, only if it is over the limit less room for one validation retry, drops whole files in the pack's own
  priority order (highest priority number first, largest first) until it fits (`review_harness/input_limit.py`).
  A request under the limit is unchanged.
- Required context (priority 0: the diff, the PR description, the review process's own files) is never dropped
  there. If it alone doesn't fit, the run stops before Codex is called and asks for a smaller scope.
- The review file records `meta.input_limit` (limit, sizes before and after, every omitted file) and
  `meta.partial_coverage`; omitted files also appear in `context_dropped` as `<path> (input limit)`. The posted
  summary shows **partial coverage** with the count, and the prompt tells the reviewer the review does not cover them.
- Behind the limit, the token-budget pass truncating a required item (`<label> (truncated)`, e.g. a very large PR's
  diff) also stops the run before the call. Before this change Codex reviewed the cut diff; now it asks for a smaller
  PR. Claude reviewers keep the old behaviour.
- The validation retry is measured too. Codex doesn't enforce `max_output_tokens`, so a long invalid reply could push
  the retry over the limit; when the full history doesn't fit, only as much of the previous reply as fits is kept
  (`meta.retry_input_limit` says so), and if not even the feedback fits, no retry is made.
- The Codex provider also refuses an oversized request itself before starting the CLI (`InputTooLargeError`), which
  covers `/respond` and any other caller.
- `--dry-run` reports what the check would leave out for a Codex reviewer, without a login.

Claude reviewers have no such limit and are unaffected. No config change is needed; projects pick this up when they
move their harness pin. A lower project cap (as in agentic-harness-notes #49) remains a valid local choice.

## GPT-6.2 reviewer template migration

> **Superseded.** The template's normal `gpt` reviewer is back on `gpt-6.1-sol`: GPT-6.2 Sol was refused with Codex CLI
> 0.164.0 on 20 Dec 2026 ([rollback note](#gpt-62-sol-refused-with-codex-cli-01640-template-back-on-gpt-61-sol)). This section is kept as history. Its consumer
> rollout is historical: don't start a 6.2 Sol migration from it. The Astra activation blocker still applies.

The template's normal `gpt` reviewer pinned `gpt-6.2-sol` from #18 until the rollback, retaining high reasoning
effort, Codex CLI 0.164.0, `CODEX_AUTH_JSON`, and the existing refresh, sandbox, timeout,
retry, run-count and context/output budgets. The matching test fixture follows it.
The separate `authors.codex` response model remains `gpt-6.1-sol`; historical review
metadata and attribution are unchanged. The existing model-family guard refuses both
GPT-6.2 variants on OpenAI-authored work, including through provider aliases.

### Astra activation blocker

The template reserves `gpt-astra` / `gpt-6.2-astra` with the same high effort,
subscription secret and CLI pin, but **leaves it disabled**. Its intended use is an
explicit `/review gpt-astra` for difficult work, replacing that run's normal reviewer.
It must never become an automatic escalation, failure fallback, second routine review
or extra scheduled review. Its present disabled state is enforced by the existing gate.

Astra's default Codex context is smaller than the current 400,000-token project pack
cap. The harness has only shared PR/project pack budgets (150,000/400,000), estimates
with characters/4, and supplies no reviewer-specific context window or compaction
settings. A pack also excludes system instructions, schema, tool overhead and later
retry/tool history from its estimate. Enabling Astra unchanged is therefore blocked;
do not silently truncate the pack, reduce the shared Sol budget, or set a larger CLI
window merely because the API advertises one.

Before enabling it, verify the pinned CLI's model catalog and effective context and
compaction limits for the subscription. Then add and test a reviewer-specific preflight
bound for the complete prompt, output/reasoning allowance and retry/tool history.
Oversize inputs must fail explicitly before a model call, identifying the limiting
reviewer and requesting an intentionally narrower scope. Also prevent any unrequested
context compaction from being mistaken for a complete review. If these guarantees
cannot be established, keep Astra disabled and report the blocker.

### Compatibility checked without model calls

The published npm package `@openai/codex@0.164.0` runs and its `exec --help` exposes
`-m`, `-s`, `-c`, `-C`, `--json`, `--ephemeral`, `--output-schema`, `-o`, and `--add-dir`,
as used by the adapter. The model argument is a string. Neither requested GPT-6.2 ID
appears literally in the installed binary; a remotely supplied model catalog may add
support. Help and binary inspection cannot prove account entitlement, model resolution,
accepted effort or effective context limits. No CLI upgrade or paid compatibility probe
is included. Offline tests use fake providers and do not establish live model access.

Official API model pages confirm the requested IDs and structured output support:
[GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) and
[GPT-6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra).
These API specifications do not establish subscription CLI defaults or availability.

### Consumer rollout (separate project changes; historical)

_Historical: superseded by the [rollback note](#gpt-62-sol-refused-with-codex-cli-01640-template-back-on-gpt-61-sol). Kept as written for #18._

This changes templates, not any existing consumer's trusted-main configuration.
The harness implementation (`review_harness/`) and workflows are unchanged by this
model update, so a config-only reviewer change needs no harness-pin migration and
does not depend on merging or repinning this template change. Each project's owner
should prepare its own configuration PR and offline validation:

- **Dalio:** inspect its trusted-main `review/config.yaml`, reviewer/author routing,
  installed CLI pin and review ownership. Change only the normal GPT reviewer to Sol;
  retain the project's evidence, finance and publication gates and existing run cadence.
- **Trading Lab:** perform the same independent config migration under its project
  owner, preserving its test environment, scopes, budgets and publication gates.
- **Harness Notes:** inspect its own trusted-main config and ownership separately;
  keep reviewer and response-author choices distinct and retain its existing gates.

For each project, verify cross-family routing, subscription setup already present,
unchanged historical attribution, workflow compatibility and dry-run prompt sizes.
A new harness SHA alone does not change the configured reviewer model. Config must
land on trusted main before subsequent runs use it. Each consumer PR should name its
one-line rollback: restore `reviewers.gpt.model: gpt-6.1-sol`, the prior known-good
reviewer, leaving the response-author model and harness refs unchanged.

Live GPT-6.2 Sol access through CLI 0.164.0 and each project's intended subscription
remains unverified by this patch. After an owner-authorized switch, watch the first
ordinarily authorized run: it is the first live compatibility test, and a model
resolution failure still consumes runner time. Restore the known-good reviewer if
the new model cannot run; do not substitute another model, effort or paid provider
silently. This documentation change requests no dedicated test or extra review run.

If a separate, owner-approved harness migration is needed, update **all four refs**
to the same reviewed full SHA: `uses:` and `harness-ref` in both
`.github/workflows/review.yml` and `.github/workflows/respond.yml`. A rollback of
that separate migration must restore all four refs together to the prior reviewed
full SHA, along with any configuration changes required by that migration. Do not
move these refs for the config-only model change described above.

Keep Astra disabled unless
its context blocker is resolved and the owner explicitly opts in for a particular run.
CRC uses a separate native review integration and needs its own assessment; these
harness template changes do not migrate it. No consumer or publication gate is changed
by this patch.

## Cross-family review migration

Before updating an existing consumer's harness pin, inspect its `review/config.yaml`.
Old templates set `default_author: claude` and `default_reviewer: fable`; that is now
refused because both belong to Anthropic. A new harness pin does not rewrite consumer
configuration. Both manual and scheduled project reviews will be skipped until corrected.

- Change top-level `default_reviewer` to an enabled reviewer from a different family than
  `default_author`. Updated templates choose `gpt` against their Claude default author.
- Ensure that reviewer's subscription credential and required workflow setup exist.
  GPT/Codex requires `CODEX_AUTH_JSON` and the existing token-refresh save-back setup.
  A Claude-only consumer must not switch to GPT without configuring that subscription path.
  It can instead leave project reviews disabled while planning a supported independent reviewer.
- Check `authors.<author>.default_reviewer` for each PR author. `/review fable` on
  Claude-authored work is intentionally refused; Claude Opus and Fable are one family.
- No API key, paid provider, extra usage or fallback is enabled automatically. Same-family
  refusals name the configuration keys to change. `/respond` is unaffected.
- Project review independence is relative to the configured `default_author`, not every
  contributor. Existing history-aware context/rounds are unchanged.

## Manual packet version 2

Requires a separate approved harness checkout anchored to fetched `origin/main`. JSON
context sections have explicit policy/source/diff roles. Linked worktrees share replay
state; fetched committed archives provide durable replay rejection after publication.
Outputs are atomic, re-export is recoverable, and `manual verify` checks archive integrity.
There is no global exactly-once guarantee for unpublished imports across independent clones.
See [manual review usage and threat model](manual-review.md). Version 1 packets from the
unmerged PR must be recreated rather than reinterpreted under version 2.

## Private manual transport authorization (Issue #16, Phase A)

Manual export/import now permits the two repository/project pairs committed in
`review_harness/manual-repositories.json`. The harness retains its separate checkout
and its own origin/main ancestry gate. Cross-repository bases must match the target's
fetched origin/main; same-repository behavior and version-2 archives remain compatible.
See [migration and security assumptions](manual-review.md#phase-a-private-cross-repository-migration-issue-16)
for pin updates, retained project paths and owner account prerequisites. No model
workflow, baseline migration or repository creation is included.
