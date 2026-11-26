See [AGENTS.md](AGENTS.md) — the shared orientation file for AI coding agents
working on this repo. That is the canonical version; this file exists so tools
looking specifically for `CLAUDE.md` find it too.

Two rules matter most, so they are repeated here:

1. **Read AGENTS.md before you change anything**, and the platform's
   `docs/<platform>.md` before you touch its connector.
2. **Document every change you make, in the same commit, in the page that owns the
   subject** ([docs/maintaining-docs.md](docs/maintaining-docs.md) lists where). That
   includes a trap you discovered without changing any code.

Answering questions from the data rather than changing the repo? Read
[docs/agent-guide.md](docs/agent-guide.md).
