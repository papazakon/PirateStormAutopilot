# Release architecture

This repository contains the published Windows executable, runtime files and
server source snapshots. Development rules and the complete module map live in
the source project's `AGENTS.md` and `ARCHITECTURE.md`.

The release is intentionally a single visible executable. On process start it
checks `update.json`, downloads a newer executable, verifies its exact size and
SHA-256, atomically replaces the same executable and restarts it. Configuration
is preserved, while game-file verification remains a separate user action.

Server snapshots under `server-source` must match the files deployed to the
VPS for that release. A modular refactor is publishable only when behavior is
unchanged, focused contract tests pass and the full suite passes.
