# 0024. Take in only the logs that changed, and keep the calls added up by hour

- Status: Accepted
- Date: 2026-12-21

## Context

`tokencur limits` took 8.8 to 9.7 s and 390 MB on the maintainer's laptop at
work, 2.4 s with nothing else running, for 179,000 calls in 2,995 log files
(9.7 GB). The history grows by about 3,000 calls a day, and hooks and
watchers run the command every minute or two.

ADR 0019 made reading the logs cost what changed. Everything after it still
cost the whole history on every run: load each file's part from the cache,
join them all, write every record to the ledger again, read every record
back and value it. What `limits` shows is mostly the last seven days.

Unchanged files cannot simply be skipped, for the reason ADR 0019 gives:
joining the files is part of reading them. A resumed session copies messages
into another file, counters in one file fill in the output of calls in
others (ADR 0017), and a forked Codex session repeats calls. One file that
changes can alter records that came from files that did not.

## Decision

**The ledger remembers the files it took in** (schema 11). `scanned_files`
holds each one's path, size and modification time, written in the same
transaction as the calls it gave. A scan lists the files and compares: with
nothing changed, it ends there. This is in the ledger and not in the scan
cache because it says what that ledger holds. A new ledger has taken in
nothing, whatever the cache knows.

**A file that changed is joined with every file it can affect.** Each reader
names what the join looks up across files, the file's *links*:

- Claude Code: each message's ids, and every session a file names: the ones
  of its calls, its lines and its counters, and the one a session continued
  in.
- Codex: each call's content key, which a fork's copy keeps.
- Kimi Code: one link for all, since a session can take its directory from
  its neighbours. Its logs are 3 MB.

`file_links` keeps them as 64-bit hashes. From the files that changed or are
gone, a recursive query follows the links they have and the ones they had to
every file it can reach. Those are joined in path order by the same code a
full scan uses; no other file's records can change. On the maintainer's logs
the largest group is 141 files with 8,888 calls.

**Any doubt means taking a file in again:**

- It was modified less than two seconds before the scan listed it (ADR 0019).
- Something other than a scan wrote to its source's rows: a person, a script.
  Triggers note the hours of every write to `usage` and a scan leaves none
  noted, so the ones it finds tell.
- It shares a link with a file of another log directory. Which version of a
  call stays then depends on the directories a scan covers
  (`$CLAUDE_CONFIG_DIR` names another) and on their order, not only on files.
- An older version of the code that reads it took it in.

An ingester without a `Reader`, such as a person's own, is read in full.

**Versions say that the reading code changed, not a hash of it.** ADR 0019
keyed the cache on the hash of whole modules, one key at a time. When a
property was added to `UsageRecord` (#73), which changes nothing a file
gives, a checkout with it read 9.6 GB again, in two minutes, and the
installed 0.17.1 would have thrown that away on its next run, and so on in
turn. Now each reader carries two numbers. `read_version` goes up when some
file could give another part than before, and `join_version` when the same
parts could give the ledger something else; the second costs seconds, not
minutes.

- A test keeps a fingerprint of the code behind each version (the syntax
  trees reached from the reader's functions, without comments or docstrings)
  and of what it gives for the fixtures. When either moves, the test fails
  and asks whether the version should.
- The cache keeps the parts of each `read_version`, and drops the ones no run
  has used for 14 days. Parts that tokencur 0.17 kept are taken over, so this
  upgrade reads no log again.
- In the ledger the newer version's word stands. An older tokencur leaves
  alone the files a newer one took in and adds what is new since; the newer
  takes only that in again.

**The calls are kept added up by hour.** `usage_hourly` has a row for each
hour, source, model, request options and side of the prompt-length threshold:
everything a price depends on (ADR 0025), so a sum costs what its calls cost
one by one. A scan or a reader adds up again the hours that the triggers
noted. `usage` gains `hour` and `moment`, microseconds since 1970: timestamps
are kept as logged, in more than one format, and compare wrong as text. With
`moment`, SQLite adds up a part of an hour by itself. The 126 parts that one
`limits` run asks for on the maintainer's ledger hold 23,153 calls: 13 ms added
up in SQLite, 87 one by one in Python.

**`limits` asks through one interface,** `Usage`: value, estimates, unpriced
calls and the first call between two moments, for every model or some.
`_Timeline` answers from records in memory, and defines the figures;
`LedgerUsage` takes whole hours from the sums and the rest from the calls.
`report` reads the same sums. `budget` has an interface of its own (ADR 0026),
and a reader of this kind behind it: a session's calls are found by an index,
and a directory's by looking at each call of the period. `export`, `outcomes`,
`recommend`, the observatory and the dashboard need each call and still load
them all, now over this scan.

**Several runs can be at it at once.** The files that changed are read before
the ledger is locked, and the rest is one transaction. A run that finds the
ledger written since it listed the files lists them again, so it never puts
back what an older version of a file said. An upgrade holds the same lock:
one run does it, and the others wait and find it done. A run that waited a
minute in vain says that another is writing. It used to say that the ledger
was unreadable, and to move it aside.

## How it is checked

- A property test takes logs through random histories (files that grow, appear,
  shrink or go, resumed sessions, late counters, subagents, forks, edits of the
  ledger by hand, upgrades, other directories, cache on and off). After each
  step the ledger must equal the one a full scan writes, call by call, with
  the same limit hits, sums and links. It found two faults of this design
  before release: calls held by two log directories, and copied Codex calls
  after a timestamp was edited by hand.
- Eleven scenarios, one for each way a change reaches another file, pass, and
  fail when only the changed files are joined.
- Another property test asks both sides of `Usage`, and then `limits`,
  `report` and `budget`, the same questions on random histories: equal to one
  part in 1e9.
- Of 122 faults put in the new code one at a time, the tests notice 117. The
  other five change no figure.
- On a frozen copy of the maintainer's logs and ledger, and four more times as
  hours of real use were added to it, every row, limit hit and meter reading,
  `limits --json` and `report` were the same as with the code before, byte for
  byte. So were `recommend`, `outcomes`, `budget` and a FOCUS export of 586 MB.

Those tests also showed a figure that was wrong before. When the meter moved
while no usage was logged here, `limits` could draw its line (ADR 0015)
through the rounding of one same value added up twice, and imply a limit from
noise. Values that close now count as one.

## Considered and left out

- **Skipping lines before decoding them.** A full read is what a new
  `read_version` costs, so this was tried: a test on the raw bytes rules out
  70% of the lines, with the same parts from 456 MB of transcripts. It saves
  4%, because the lines it skips are short and the search costs almost what
  decoding them does. Asking the cheapest question first when looking for
  typed prompts was worth more: those files read in 3.6 s instead of 4.7.
- **Reading only what was appended.** A session that grows is read whole each
  time, tens of MB for a long one, which is most of a run's time now. Keeping
  a part that can be continued would mean trusting that nothing before the end
  was rewritten.
- **Reading files in parallel.** Only the rare full read would gain.

## Consequences

On the frozen copy, with nothing else running:

| `tokencur limits` | Before | Now |
|---|---:|---:|
| Nothing new | 2.4 s, 395 MB | 0.13 s, 36 MB |
| Two hours of use: 14 files, 65 MB, 707 calls | 2.9 s, 394 MB | 0.46 s, 39 MB |
| The first run after the upgrade | | 3.2 s, 267 MB |
| Every log read again (9.7 GB) | 40 s, 395 MB | 37 s, 244 MB |

- The time follows what is new. What still grows with the history is listing
  the files, 27 ms for these 3,000.
- A first run writes more than it did. Where there is little to read next to
  the calls it shows: a million synthetic calls take 23 s instead of 13.
- The ledger grows from 66 to 92 MB, and holds more about the logs: their
  paths, sizes and times, and hashes of the ids they share. SECURITY.md lists
  it. The scan cache keeps 0.17's parts next to its own for 14 days, 118 MB
  instead of 59.
- An older tokencur refuses a ledger of schema 11, as with every upgrade, so
  an installed copy and a checkout have to move to this version together.
- Whoever changes how logs are read has to decide whether a version goes up,
  with the test as a reminder. Two branches that each raise a different one
  come to the same total and could take each other's files as their own until
  one of them is rebased.
- A migration that adds a column the logs fill has to raise `read_version`, or
  the files already taken in would never fill it.
- Another `LONG_PROMPT_TOKENS` needs a migration that adds the calls up again.
- A day in `report` is the call's UTC day, the one its price and `--since`
  already used. Only a log that states times with an offset could tell the
  difference, and none of the three does.
- What a full scan got wrong, this one gets wrong too. A subagent's calls take
  their full output from counters in the main transcript (ADR 0017), and lose
  it if that file is deleted while the subagent's own stays. None of the
  maintainer's 1,190 subagent logs has lost its main transcript.
