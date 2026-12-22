# Security policy

## What tokencur touches

- **Reads**, read-only, the local logs of coding agents
  (`~/.claude/projects`, `~/.codex/sessions`, `~/.kimi-code/sessions`) and
  only their usage metadata: token counts, model ids, timestamps,
  workspace and session ids, the request and message ids that keep a call
  from counting twice, the agent's version, the request options that
  change a call's price, whether a Claude Code call's line records a stop
  reason (a subagent's never does, see ADR 0017), the directory each call
  ran in (for Kimi Code, the `cwd` field of each session's `state.json`),
  and the cost, output-token and API-time counters Claude Code writes when
  a session ends, with when they began and the session each one continued
  in. Log lines and Kimi Code's `state.json`
  files are decoded as JSON to reach those fields; message content is
  never read into a record, stored or logged. A test asserts that none of
  it reaches the public observatory output, and working directories stay
  in the ledger: never in the FOCUS export or the observatory.
- **Runs git**, read-only, for `tokencur outcomes`: `git log`,
  `git rev-list`, `git patch-id`, `git rev-parse`, `git symbolic-ref` and
  `git config user.email` and `git config tokencur.branch` (the branch a
  repository's work lands on, when it names one) in the repositories the
  agents worked in. From
  each commit it reads the hash, the author's name, email and date, the
  `Co-authored-by` trailers and the lines changed, to count commits,
  agent signatures and lines; the tree hash, to match CI runs to the
  code they tested; the whole message only to find
  `This reverts commit <sha>`; and the diff only as input to
  `git patch-id`, to recognise a rebased copy. When the ledger holds CI
  runs, `outcomes --sessions` also runs `git remote get-url origin`, to
  know which repository's runs apply. Nothing from a repository is
  stored or published. `tokencur prices` also runs `git log` and
  `git show` in the current directory, on the pricing snapshot's history
  in a tokencur checkout. tokencur never runs `git fetch`, and
  `outcomes` runs git with `GIT_NO_LAZY_FETCH`: with git 2.45 or newer, a
  partial clone is reported as unreadable rather than left to download
  the objects it is missing.
- **Message origin**: for `outcomes --sessions`, and whenever `doctor`
  reads Claude Code's counters, whether a person typed each Claude Code
  message: the line's sidechain, meta and compaction flags, the origin
  Claude Code records or, on lines from before it recorded one, whether
  the content is plain text and the types of its blocks. Never the text.
- **Claude Code's usage meter**: `tokencur limits`, and `tokencur budget`
  for a five-hour budget, read Claude Code's
  state file (`~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`) and
  take one key, `cachedUsageUtilization`: when it was fetched and, for
  the five-hour and weekly limits, the percent used and the reset. The
  file also holds account details and project settings; it is decoded as
  JSON to reach that key, and nothing else in it is read into a record,
  stored or shown (ADR 0015).
- **Plans file**: `tokencur limits` reads `subscriptions.json` from the
  current directory, else `$XDG_CONFIG_HOME/tokencur/subscriptions.json`
  (`~/.config/tokencur/...`), or the file `--plans` names.
- **Budgets file**: `tokencur budget` reads `budgets.json` from the same
  places, or the file `--budgets` names. With `--watch` it also reads the
  sizes and times of the agents' logs, and from the files Claude Code keeps
  for its running sessions (`~/.claude/sessions/*.json`) only the session and
  process ids, to tell whether one that could still spend is open.
- **Plan limits**: for `tokencur limits`, the `quotaLimits` metadata
  Claude Code logs when a subscription limit turns a request away: its
  `status`, `rateLimitType` and `resetsAt`, with the line's timestamp,
  session, request and message ids. Only lines holding a `quotaLimits` key
  are decoded; the notice's text is never read.
- **Writes** the ledger at `~/.local/share/tokencur/ledger.sqlite3`
  (honours `$XDG_DATA_HOME`, or `$TOKENCUR_LEDGER`), created readable by
  its owner only (`0600`, directory `0700`). Before a schema upgrade it
  copies the ledger next to itself as `<name>.schema-<N>.bak`, also
  `0600`. CI runs you import, the plan limit hits in the logs and the usage
  meter readings `tokencur limits` or `tokencur budget` finds are kept there
  too. So that a run reads only the logs that changed, it also holds each
  log file's path, size and modification time, 64-bit hashes of the message,
  session and call ids that tie one file to another, and whether each of its
  rate-limit stubs could be read, under its request and message ids or a hash
  of the line; and the calls added up by hour and model (ADR 0024). `export`
  writes the CSV you name, and `observatory` and `prices` write their pages
  where you point them (by default `docs/observatory` and `docs/prices` under
  the current directory).
- **Writes** a scan cache at `~/.cache/tokencur/scan-cache.sqlite3`
  (honours `$XDG_CACHE_HOME`, or `$TOKENCUR_CACHE`; `off` turns it off),
  `0600` in a `0700` directory. It holds what each Claude Code
  transcript and Codex rollout gave the scan: the fields listed above,
  never message content. A rate-limit stub without ids is kept as a hash of its line
  (ADR 0019). When a version of tokencur reads the logs another way, what the
  one before kept stays until no run has used it for 14 days (ADR 0024).
  Deleting the cache only costs one full read of the logs.
- **Network**: none at runtime, with one exception: in a partial clone,
  git downloads the past versions of the pricing snapshot that
  `tokencur prices` asks for. Six scripts go online when you run them:
  `scripts/update_pricing_snapshot.py` downloads the LiteLLM price database
  and `scripts/price_page_watch.py` Anthropic's public pricing page (the
  daily price-watch action runs both); `scripts/validate_focus.py` and
  `scripts/focus_watch.py` download the FOCUS rules from GitHub (CI and the
  weekly focus-watch action run them). The two watches also keep an issue
  on GitHub through `gh`, unless given `--dry-run`.
  `scripts/fetch_runpod_billing.py` downloads your RunPod billing history
  (pods and network volumes) from api.runpod.io, sending the API key only
  in the Authorization header and never writing it; and `scripts/fetch_github_ci.py` lists one GitHub Actions workflow's
  runs. It runs `git remote get-url origin` to find the repository unless
  you name it, and it needs no token for a public repository. A token
  you set in `$GITHUB_TOKEN` or `$GH_TOKEN` goes only to api.github.com,
  in a header dropped on any redirect, and is never written.
- **Billing exports and CI captures** saved by those scripts stay in
  `~/.local/share/tokencur/raw/`, readable by their owner only.
  `tokencur import runpod FILE` keeps from each row the pod id, the
  billing period, the amount, the GPU time and the disk billed, in the
  ledger. `tokencur import anthropic-cost FILE` and `openai-costs FILE` keep
  each line's period and amounts and the labels and ids it is split by, and
  the FOCUS export has them. In a report split by person those are the ids of
  users, service accounts and API keys: never a key's secret, nor the name and
  e-mail address next to an id, though a Google Cloud id can be an e-mail
  address itself. A CI capture holds, for each run, only its id and attempt, its
  event, status and conclusion, the commit it checked out with that
  commit's tree hash, and its times: never a commit message, a name, an
  email, a branch or a job log. `tokencur import github-ci FILE` keeps
  those fields, with the repository's owner/name, the workflow and the
  capture time, in the ledger; they are never exported or published.
  The published pages make no external requests.
- **Dependencies**: none at runtime. Optional extras and dev tools are
  tracked by Dependabot; GitHub Actions are pinned to commit SHAs and run
  with least-privilege tokens.

The main data-integrity risk is a wrong rate in the vendored price
snapshot, which is third-party, community-maintained data. Mitigations: a
curated card that wins over the snapshot, a daily comparison of that card
with Anthropic's own pricing page, retention of retired models at their last
known rate, and the test suite running before any refresh is committed.

## Verifying a release

Release files are built by the release workflow, which signs a build
provenance attestation for each one. Check that a file you downloaded was
built from this repository:

```bash
gh attestation verify tokencur-X.Y.Z-py3-none-any.whl --repo pach-boop/tokencur
```

The pricing snapshot every cost is computed from is published the same way,
as `tokencur-pricing-snapshot-X.Y.Z.json` with its own attestation:

```bash
gh attestation verify tokencur-pricing-snapshot-X.Y.Z.json --repo pach-boop/tokencur
sha256sum tokencur-pricing-snapshot-X.Y.Z.json   # equals what `tokencur doctor` prints
```

## Supported versions

The latest release and `main`. Older versions are not patched.

## Reporting a vulnerability

Report privately through GitHub's private vulnerability reporting:
<https://github.com/pach-boop/tokencur/security/advisories/new>

Do not open a public issue for a security problem. You will get an
acknowledgement within 7 days and a fix or a clear answer within 30.
Credit goes in the advisory and the changelog unless you prefer otherwise.
