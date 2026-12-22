# Claude Code status line and hooks

Small commands that put tokencur's numbers where a Claude Code session can see
them. None of them calls a model, so they cost no tokens of their own. They
live in one file, `tokencur_hooks.py`, standard library only, and read
[`tokencur limits --json`](../../README.md#plan-limits-how-much-of-a-subscription-is-left)
and [`tokencur budget --json`](../../README.md#budgets-an-alert-while-there-is-still-something-to-decide)
through a cache.

| Command | Wired as | What it does |
| --- | --- | --- |
| `statusline` | status line | This session's context against a cut (green, yellow from 250k, red from 300k), then the plan limits, and a model's own weekly limit when the meter lists one: `ctx 216k │ week 68% · 5h 15% · Fable 76%` |
| `session-start` | `SessionStart` hook | Logs the start and tells the new session how close the limits are, when the week's pace reaches its limit, and how to measure its own context |
| `session-end` | `SessionEnd` hook | Logs the end |
| `budget-alert` | `PostToolBatch` and `UserPromptSubmit` hooks | Tells the session each alert its budgets cross, once (see [Budget alerts](#budget-alerts)) |
| `context ID` | run by hand, or by the agent | A session's real context, from its transcript (`ID` can be a prefix) |
| `refresh`, `refresh-budget` | started by the hooks | Run `tokencur limits --json` and `tokencur budget --json` into their caches, one at a time, at the lowest priority |
| `watch` | systemd timer | A desktop notice once per step a limit crosses: week 85 % and 95 % (a model's own weekly limit, such as Fable's, too), five hours 65 % and 85 % |

## Why

- **Context drives cost.** Every call rereads the whole context, so a long
  session costs more per call the longer it runs. A cut (300k tokens by
  default) is a point to start a new session at the next natural break.
- **An agent's own estimate of its context runs low.** It does not see the
  system prompt or the tool definitions. On the maintainer's sessions the gap
  was 50k to 110k tokens. `context` reads what the API reported on the last
  call instead, and the session-start notice gives each session the command
  with its own id.
- **Several sessions share one plan.** The cache lets every status line and
  every new session show the same limits without each running tokencur, which
  takes minutes the first time it reads a large history.
- **An agent does not see what it spends.** Neither do you, until you look.
  An alert that reaches the session while it works leaves something to decide.

## Install

1. Install tokencur (`pip install tokencur`) and clone this repository; the
   examples assume `~/src/tokencur`. Check that `tokencur limits --json` works.
2. Add the status line and the hooks to `~/.claude/settings.json`, merging
   them with what is there already: `settings.example.json` has the blocks.
   Use the full path to the clone. `budget-alert` does nothing until there is a
   budgets file.
3. Optional, Linux with systemd: the limits watch.

   ```sh
   cp contrib/claude-code/systemd/tokencur-limits-watch.* ~/.config/systemd/user/
   # edit ExecStart (and TOKENCUR_BIN if tokencur is not on the system PATH)
   systemctl --user daemon-reload
   systemctl --user enable --now tokencur-limits-watch.timer
   ```

   It does nothing while no `claude` process runs, and needs `notify-send`.

New sessions pick the hooks up; the first one starts the first measurement.

## Budget alerts

Write your budgets in `~/.config/tokencur/budgets.json`
([the format](../../README.md#budgets-an-alert-while-there-is-still-something-to-decide)),
check them with `tokencur budget`, and wire `budget-alert` to both events, as
`settings.example.json` does. A session that crosses an alert then reads, before
its next call:

```text
[tokencur] Budget alert for this session, measured Wed 14:05: each session · 3f9c1d2e is past 70% of its budget: $8.83 of $12.00 (73%), usage value at API list prices. At the last hour's pace ($2.94/h) it runs out around Wed 2026-12-16 15:09 CST.
```

- **You see it too**, as a warning in the conversation.
- **Once.** Each session is told an alert once in the budget's period, and of
  several shares crossed since the last look only the highest. It is told again
  only after the budget was seen short of it: a context that was compacted and
  grew back, or five hours that were reset early. A budget that several
  sessions draw on tells each of them, and says how many they are.
- **Subagents** spend from the same budget and do not see what their session
  was told, so each hears of the money once as well.
- **It never holds a session up.** The hook reads the last measure, and leaves
  the next to a process in the background: one for all the sessions, at most
  once a minute and never more than a tenth of one core. So an alert arrives a
  minute or so after it was crossed.
- **It never breaks one either.** Whatever fails, the hook exits 0 and says
  nothing, with the reason in Claude Code's debug log (`claude --debug`). When
  the budgets could not be measured for five minutes the session is told so,
  once, with the error: silence would read as good news.
- **It states facts and stops nothing.** What the agent should do about them is
  yours to say, in your `CLAUDE.md`. For example:

  ```text
  When tokencur says a budget is past 90% or spent, finish the step at hand,
  write down where things stand, and ask me before starting anything else.
  ```

For other agents, or a script of your own, `tokencur budget --watch` prints the
same alerts to its output.

## Settings

All optional, from the environment of Claude Code (or of the systemd unit):

| Variable | Default | |
| --- | --- | --- |
| `TOKENCUR_BIN` | `tokencur` | the tokencur command |
| `TOKENCUR_PLANS` | tokencur's own default | a `subscriptions.json` for `--plans` |
| `TOKENCUR_BUDGETS` | `~/.config/tokencur/budgets.json` | the budgets to alert on, by its full path; one file for all the sessions, so a `budgets.json` in a project's directory is not looked for |
| `TOKENCUR_BUDGET_EVERY` | `60` | seconds between two measures of the budgets, at least |
| `TOKENCUR_STATE_DIR` | `$XDG_STATE_HOME/tokencur-hooks` | the caches `limits.json` and `budget.json`, the session log `sessions.tsv`, the watch marks, and which alerts each session was told (cleared after 30 days) |
| `TOKENCUR_CONTEXT_CUT` | `300000` | context past which to start a new session |
| `TOKENCUR_CONTEXT_WARN` | `250000` | context at which the status line turns yellow |
| `TOKENCUR_WATCH_WEEK` | `85,95` | weekly steps, in percent; a model's own weekly limit takes them too |
| `TOKENCUR_WATCH_5H` | `65,85` | five-hour steps, in percent |

## Limits

- The percent is what `tokencur limits` measures: by Claude Code's own meter
  when it was read in the current window, else against the lowest ceiling hit
  on the plan. It is a gauge, not a balance.
- A `~` before a percentage (`week ~68%`) says that an estimate moves it: until
  a new model has a published price, its calls are valued at an older one's
  ([ADR 0025](../../docs/adr/0025-a-new-model-never-goes-blind.md)).
- The status line shows the cache's age once it is an hour old: the cache is
  refreshed when a session opens and, with the timer, every 20 minutes.
- The watch is Linux-only (`pgrep`, `notify-send`, systemd). The status line
  and the hooks run wherever Python 3.11 does; on Windows two refreshes can
  overlap, which costs time but no harm.
- `budget-alert` runs after every batch of tools and takes about 45 ms, half of
  it Python starting. A `python3` that is a pyenv shim adds another 100 ms or
  so: name the interpreter itself (`/usr/bin/python3`) in the settings.
- A session's own figure reads low while it is open, by what its subagents
  wrote ([ADR 0017](../../docs/adr/0017-fill-in-subagent-output-from-the-agents-counters.md)):
  leave room for that in the amount.
