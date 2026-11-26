# Maintaining the documentation

Read this before you commit anything. It is the procedure for keeping the documentation true,
and it applies to every agent and every person who changes this repo.

## The rule

> **A change is not finished until the documentation says the new thing, in the page that owns
> the subject, in the same change.** Code, behaviour, a flag, a table, a column, an environment
> variable, a trap you discovered, a number you verified: each gets written down in the one
> place where the next reader will look for it.

Why this is a hard rule here and not a nicety: the next agent has none of your context. Most of
what is in these pages was learned by shipping a wrong number first, and the cost of a stale
page is the same mistake made again. Documentation that lands "later" tends to land never, and
documentation that lands in a different place than the next reader looks is the same as none.

"The same change" means the same commit. If you genuinely have to land code first, the
documentation follows before you stop working, not in a future session. A docs-only commit is
prefixed `Docs:` like the rest of the history.

## Where each kind of knowledge lives

There is one owner per subject. Put it there, and link to it from elsewhere instead of copying.

| Subject | Owner |
|---|---|
| How one platform works: setup, usage, tables written, traps, tests | `docs/<platform>.md` |
| Which table holds what, who writes it, what its key and time column are | [data-dictionary.md](data-dictionary.md) |
| How an assistant should query the data and report on it | [agent-guide.md](agent-guide.md) |
| Cross-cutting data rules, engineering rules, statuses, MCP server security, working agreements | [AGENTS.md](../AGENTS.md) |
| First-time setup procedure for an assistant | [SETUP_AGENT.md](../SETUP_AGENT.md) |
| First-time setup for a person | [setup-manual.md](setup-manual.md), [setup-with-ai.md](setup-with-ai.md) |
| `sync_log` statuses, health checks, `pipeline_runner.py`, alerts, scheduling | [health.md](health.md) |
| `notify.py`, `backup_db.py`, `offsite_backup.py`, `disk_probe.py`, `bq_mirror_sync.py` | [operations.md](operations.md) |
| Team / `--http` sharing, token, HostGuard, certs | [SHARING.md](../SHARING.md) |
| Opt-in Google Sheets / Apps Script MCP write tools | [google-sheets.md](google-sheets.md) |
| Every environment variable, and where to get its value | `.env.example`, plus the platform page's Setup section |
| The platform index, the MCP tools table, the core tests table, cross-cutting config | [README.md](../README.md), which **stays an index**: add a row, do not grow its body |
| Why a line of code is the way it is | A comment at that line, explaining *why* rather than *what* |

## What did you change? Update these

Find your change in the left column and do everything in the right one. If your change is in
several rows, do all of them.

| You changed | Also update |
|---|---|
| **Added a platform or standalone script** | A new `docs/<platform>.md` (template below) or a new section in the existing page; one row in README's *Connectors, by platform* table (flag it **write-capable** if it can change a live account); its tables in the [data dictionary](data-dictionary.md); `.env.example`; the *Layout* block in AGENTS.md if it is a new kind of file; `warehouse_health.py` defaults (key them on the `sync_log` platform name, and name the `platform` that activates them so an unconfigured platform stays quiet); a step in `pipeline.example.json`; hermetic tests, and the Tests line of its page |
| **Added, renamed or dropped a table, view or column** | The page's Tables section; the data dictionary row (key, time column, kind); `warehouse/schema.sql` and `MIGRATIONS` in `warehouse/db.py` if it is a shared table; the health default that reads it, if any |
| **Added or changed a CLI flag or its default** | The script's module docstring Usage block *and* the page's Usage section. Say which grains or subcommands the flag applies to |
| **Added or changed an environment variable** | `.env.example` (a comment saying where to get it), the page's Setup section, and README's Configuration table if it is cross-cutting. Say whether the script skips, degrades or errors when it is unset |
| **Changed behaviour**: windows, retries, pagination, which rows are written, `NULL` versus 0, what logs `ok` / `degraded` / `error`, exit codes | The page's Notes or Traps, stated as behaviour and not just as a name. If it is a cross-cutting rule, AGENTS.md as well |
| **Added or changed an MCP tool, its signature or its output** | README's MCP tools table and its bullet, the tools table in [agent-guide.md](agent-guide.md), the MCP section of AGENTS.md, and the tests that pin it |
| **Touched a server security property** (read-only open, denied columns, loopback bind, HostGuard, the writes flag) | The security list in AGENTS.md, [SHARING.md](../SHARING.md), README, and say so explicitly in the commit message |
| **Added a test file, or grew one** | The Tests line of the page that owns the script. If it covers a core connector or the server, README's core tests table too |
| **Found a trap, measured a retention floor, or caught a wrong number** | The page's Traps or Notes, with the date and whether it was *verified live* or *assumed*. This applies even when you changed no code |
| **Renamed or removed a script, table, flag or page** | Search every doc for the old name (`git grep -n "old_name"`) and fix each hit, including docstrings and comments. A reference to something that no longer exists is worse than silence |
| **Made a script able to write to a live account** | The page's Usage (dry-run by default, the exact flag that executes), the *write-capable* flag in README's table, and the exclusion list in [SETUP_AGENT.md](../SETUP_AGENT.md#rules-that-override-everything-else) |

## Platform page template

Every platform page has the same shape, so a reader can jump straight to the part they need.
[postscript.md](postscript.md) is a short, current example. Include a section only if it has
something true to say.

1. **Title and one line** saying what the platform gives us.
2. **Scripts**: each script, whether it is core (`run_sync.py`) or standalone, the endpoints it
   calls, its pagination style, and the tables it owns.
3. **What the API does NOT have**, when the absence would tempt someone to look for it.
4. **Setup**: every environment variable, where to get it, scopes and approvals, and any
   one-time sign-in helper. Quote the console steps; do not invent them.
5. **Usage**: runnable commands, then a flag table with defaults and which grains each applies to.
   Say what `--dry-run` / `--probe` does, or that the script has none.
6. **Tables**: one row per table with its grain and anything surprising (units, `NULL` meaning,
   cumulative versus daily).
7. **Traps / Notes**: numbered, each with the evidence. Include the retention floor, rate limits,
   what a partial period looks like, and every definitional difference from the platform's own UI.
8. **Status**: the `sync_log` platform name(s), what logs `ok`, `degraded` and `error`, and the exit code.
9. **Tests**: each test file and what it pins.

## Writing standards

- **Be exact.** Real script names, flag names, column names, env var names and values. A reader
  should be able to paste a command from the page.
- **Document behaviour, not only names.** Exit codes, which status gets logged, `NULL` versus 0,
  which flags apply to which grains, what an empty result means. Past audits found most of the
  real errors there, not in the names.
- **Say how sure you are.** "Verified live on 2026-11-25" and "assumed, not measured" are
  different claims, and a later reader cannot tell them apart unless you say which.
- **Explain why.** The code already says what it does. The page should say which of several
  plausible readings of an API is right, and which one has already produced a wrong number.
- **Write for two readers**: a person skimming and a model with no context. Short sentences,
  concrete examples, tables for lookups, no marketing language.
- **Never put a secret, a real token, a customer's data or an internal hostname in a doc.**
  Use obviously fake placeholders. `.env` stays out of the repo.
- **Link, do not copy.** One owner per subject (above), relative links everywhere.
- **No filler.** If a section would only say "none", leave it out.

## Verify before you commit

A doc that is internally consistent can still be wrong. Check each claim against the code, not
against another doc. These checks are cheap; run the ones that match your change. They are bash
(Git Bash on Windows).

```bash
# 1. Flags: compare the page's Usage block with what the script really accepts
python <script>.py --help
git grep -n "add_argument\|add_parser" -- <script>.py

# 2. "Opt-in" and "default" claims: look at the fallback, not just the docstring
git grep -n "args.only\|or ALL\|default=" -- <script>.py

# 3. Environment variables: anything printed here is read by code but missing from .env.example
git grep -hoE "(os\.getenv|os\.environ\.get|os\.environ)(\(|\[)[\"'][A-Z][A-Z0-9_]+[\"']" -- '*.py' ':!tests' \
  | grep -oE "[A-Z][A-Z0-9_]{2,}" | sort -u > /tmp/env_code.txt
grep -oE "^#? *[A-Z][A-Z0-9_]+=" .env.example | tr -d '#= ' | sort -u > /tmp/env_example.txt
comm -23 /tmp/env_code.txt /tmp/env_example.txt

# 4. Tables: anything printed here is created by code but missing from the data dictionary.
#    (`is`, `only` and `pattern` are false hits from prose that contains "CREATE TABLE".)
git grep -hoE "CREATE (TABLE|VIEW)( IF NOT EXISTS)? +[a-z_0-9]+" -- '*.py' '*.sql' ':!tests' \
  | awk '{print $NF}' | sort -u > /tmp/created.txt
grep -oE '^\| `[a-z_0-9]+`' docs/data-dictionary.md | tr -d '|` ' | sort -u > /tmp/documented.txt
comm -23 /tmp/created.txt /tmp/documented.txt

# 5. Test files: every one should be named in some doc
for f in tests/test_*.py; do git grep -q "$(basename "$f")" -- '*.md' || echo "undocumented: $f"; done

# 6. Dangling references after a rename or removal
git grep -n "old_name"
```

Then run `python -m pytest -q`. It is hermetic and takes seconds. A few tests already guard
documentation-adjacent facts (for example that `pipeline.example.json` only names scripts in
this repo, and that every default health freshness table is one this repo creates), so a
doc-shaped change can still break the suite.

Finally, read your diff once as the next agent: could someone with no context act correctly on
this page alone?

## Recurring gaps

These are the mistakes past documentation audits of this repo kept finding. Check for them on
purpose.

- A new test file never added to its page's Tests line, or to README's core tests table.
- README's prose for a test file describing the behaviour from before your change.
- A page covering the new feature thoroughly while a behavioural change to an *existing*
  script in the same diff goes unmentioned. Check every file you touched, not only the new ones.
- An environment variable read in code but absent from `.env.example`, or the reverse.
  `os.environ["X"]` direct indexing and commented-out defaults both fool a naive grep.
- A new flag missing from the Usage block, or a flag table that lists only some grains.
- A claim that something is "opt-in" or "not the default" that the argparse fallback
  contradicts. A docstring and a page can agree with each other and both be wrong.
- A table added with no row in the data dictionary.
- A page that describes the API a script *calls* but not what it *stores*: filters in the
  request body, who writes which env var, what is dropped.
- Usage blocks with stray line-continuation fragments, or a script reference to something that
  is not in this repo.
- Mixed line endings: some docs are CRLF with LF sections. A scripted find-and-replace must
  handle both, or use an editor that preserves them.

## Done means

1. Every row of the table above that applies to your change is done.
2. The verification commands that match your change print nothing unexpected.
3. `python -m pytest -q` passes.
4. Anything you learned that is not obvious from the code is written in the owning page, dated,
   with *verified* or *assumed*.
5. You have not made a claim in a doc that you did not check against code.
