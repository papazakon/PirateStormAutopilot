# PirateStorm Autopilot development rules

Read `ARCHITECTURE.md` before changing code. These rules apply to every
client, relay and release change in this directory.

## Non-negotiable behavior

- Preserve existing manual game behavior. Automation may call established
  game actions, but it must not replace original buttons, handlers or flows.
- Keep one visible `PirateStormAutopilot.exe`. The updater checks GitHub on a
  real process start, verifies size and SHA-256, atomically replaces that same
  executable and restarts it. Do not introduce a companion client executable.
- Preserve all user configuration. Migrations may add or normalize fields but
  may not reset groups, binds, credentials or UI settings.
- Do not send live game requests, commands, login attempts or item actions
  during development without explicit approval for that exact action.
- Do not publish a refactor together with an unverified functional change.
  First publish a stable functional build, then refactor from that baseline.

## Module boundaries

- Check the implementation status at the top of `ARCHITECTURE.md`. Its target
  section describes future work. Verify behavior in the owning source.
- For UI changes keep page rendering in `ui_*views.py`, reusable controls in
  `ui_widgets.py`, and geometry in `ui_layout.py`. Register page modules in
  `ui_modules.py`. Run `test_ui_modules`, `test_ui_alignment` and
  `test_menu_surface` using an offline controller.
- Keep profile migrations compatible with old files. Test an unreadable root,
  a malformed profile beside a valid one, an external edit, a locked file and
  a save followed by a fresh read. Preserve user data on every failed save.
- Distinguish a local edit, a successful disk write and a fresh server status.
  Avoid treating a transport timeout as proof of the outcome of an action.
- A refactor must retain feature timing, thresholds, bindings, defaults and
  calculation order. Record any intended behavioral change with a regression
  test and compare the affected methods against the baseline separately.

- Put domain decisions in a small feature module. UI code renders and edits
  state; it must not contain scheduling, packet parsing or retry policy.
- Server packet parsers are passive: bytes in, validated state out. They must
  not render UI or issue automation commands.
- Schedulers consume validated state and explicit configuration. They must not
  inspect Tk/Qt widgets or client files.
- Transport code only moves typed data and reports failures. It must not invent
  feature defaults or silently change an enabled bind.
- A feature module must not import unrelated features. For example, bonus-map
  code must not import arena, repair, finisher or groups.
- Share cross-feature behavior only through a narrow documented contract. Do
  not copy bind, retry, cooldown or synchronization logic into a new feature.
- Keep stable compatibility wrappers when moving code. Remove them only in a
  separately reviewed cleanup after callers and tests have migrated.

## Required workflow

1. Inspect current source, published manifest and dirty files. Never overwrite
   unrelated user changes.
2. Describe the behavioral contract and identify the owning module.
3. Add focused contract tests before or with a refactor.
4. Run targeted tests, then the complete test suite.
5. Build from the independently verified base executable, not from an installed
   or partially updated executable.
6. Verify the frozen executable contains the intended version.
7. Deploy server files, compile them and verify the service is active with no
   restart loop.
8. Publish the executable and source in one commit, then publish `update.json`
   with the exact commit-pinned URL, size and SHA-256.
9. Verify the remote manifest and downloaded artifact independently.

## Diagnostics and compatibility

- Log unexpected or impossible state with enough identifiers to reconstruct
  the decision. Never hide a synchronization fault by pretending success.
- Prefer authoritative game events, with periodic reconciliation only as a
  reliability fallback.
- A bind's master enable, current activation and mode are separate states. A
  hotkey must never toggle the master enable flag.
- Timing and retries belong to their feature. Repair timing must not leak into
  arena, groups or finisher behavior.
- Snowy Ballad has exactly one packet-command owner. While a revisioned start,
  update or stop has an ambiguous result, keep the local path gated and retry
  the complete snapshot. A timeout is not proof that the VPS rejected it.
- Keep Snowy world parsing and decisions in `server_autopilot.py`. Map entry
  remains a client action. Anchor movement and attack deadlines to the
  gateway's actual `write_mono`, not to an earlier planning timestamp.
- An explicit finisher rocket rejection may retry the same rocket while the
  selected target is still alive and eligible. Missing results must never
  cause a blind consumable retry.
- Treat old configuration as an input contract. Normalize it at one boundary
  and keep the internal representation consistent.

