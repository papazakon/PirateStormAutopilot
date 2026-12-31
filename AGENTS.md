# PirateStorm Autopilot agent entry point

The editable source lives in the project source tree. Before changing or
publishing this repository, read `ARCHITECTURE.md` and the source-tree
`AGENTS.md`.

Release invariants:

- publish one visible `PirateStormAutopilot.exe`;
- preserve user configuration;
- keep functional fixes and structural refactors in separate verified builds;
- commit only intended release files and preserve unrelated dirty files;
- publish `update.json` only after the executable commit exists;
- use an exact commit-pinned download URL, byte size and SHA-256;
- verify the remote manifest and artifact after pushing.

