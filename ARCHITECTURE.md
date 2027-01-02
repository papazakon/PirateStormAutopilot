# Architecture map

PirateStorm Autopilot is a single Windows client plus a VPS relay. The product
is one executable, but its source is divided into feature modules with explicit
contracts so one feature can be changed without destabilizing another.

## Local implementation status

The release baseline for `2027.01.02.55` is `2027.01.02.54`.
Version `.31` was never published. A candidate is not a release until
the frozen EXE, updater compatibility, commit-pinned manifest and deployed
VPS service have all been verified.

Implemented in the current source:

- Arena .55 adds independent optional following and an emergency profile.
  Both default off. Follow only eligible visible players. Use an offset
  within 30 units, respect manual overrides and suspend movement during stun.
  A low HP crossing triggers one run. Re-arm only above the threshold.
  Settle earlier writes, preserve shared windows, restart the original
  primary list from its first step and keep the moon wait cursor on renewal.
  On removal or sinking cancel all pending work and disarm one-shot mode.
  The two consumable -15% reload effects exclude one another only for
  their active duration, independently of the captain's reload order.
- Arena .54 keeps the opening delay editable from zero even with multiple
  steps. Removing the opener retains that delay on the first slot. The
  shared gap applies to later steps and to the next control after a miss.
- Arena .53 reads the current guild from message 1004 and visible ship tags
  from 1012. Guild tags belong to the current session. Clear ship entries on
  removal or map change. Only manually selected exclusions persist. Match
  exact case-folded tags without display brackets. With a nonempty filter
  skip unknown ships until identified, allow confirmed guildless ships and
  cancel pending work on live exclusion without consuming the one-shot.
  Never filter manual commands or change other automation modules.
- Arena 2027.01.02.52 requires the matching relay for dual triggers and priorities.
  Keep the original incoming series as series_profile. outgoing_profile is a
  detached initial copy with no counter. waiting_profile starts empty. Both
  new triggers default off. First cannon event observed by the relay selects
  one primary series for that opponent. After completion a fresh enabled
  cannon event replays that list from step one in continuous modes. Losing
  the target clears that choice. Never queue shots during a run or let the
  final counter result trigger a new one. Legacy plain actions keep their
  quiet period. Changing the inactive list cannot reinterpret a pending
  result. The counter belongs to incoming only.
- Each step owns its own delay and a primary action plus optional alternatives.
  Keep the three control items separate from ordinary alternatives in both
  directions. After a skip, keep the next delay relative to the last actual
  non-rejected write. Before the first write, try the next usable step now.
  Never move actions between steps. Recheck availability in priority order
  at each dispatch opportunity. A missing item, personal cooldown or invalid
  range costs no shared window. Only control items wait for a target effect
  (59 and 82 use effect 7, mine 119 uses effect 53). After a miss, reconsider
  unspent options including a formerly distant mine at the next shared window.
  One successful action completes the step. Guard checks concern only those
  three items. A rocket sent over existing effect 7 requires its own hit
  result. A repeated effect alone cannot override a miss. Anonymous hits
  need matching consumption. Own stun pauses selection,
  including cooldown skips, without resetting the original shared window.
  Keep processing acknowledgements while stunned. Recheck availability on release.
- Record visible effect events even when the arena is disabled. Effects 1
  and 6 require explicit removal for guarded controls. Only a known onset
  of effect 1 gives the optional waiting list a ten-second estimated budget.
  Reserve the final shared gap (default 801 ms). A sighting with an already
  active effect has unknown age. Run optional steps without reserving the
  tail until removal. A standalone reactivation renews the estimate without
  restarting that list. A repeated snapshot does not renew it. If removal
  is still missing after an extra 300 ms, release only the reservation and
  continue optional work with unknown remaining time. The timer
  does not release a guard. Early removal cancels optional work immediately,
  preserving any already consumed shared interval. Ordinary primary actions
  continue normally until an eligible guarded control actually has to wait.

- Ballad sidesteps keep their pending response deadline. After confirmation,
  preserve the short lateral leg while allowing independent shots. Manual
  steering, map changes and real stalls still invalidate it. A visible
  chest proves water at its location. Remember a failed approach locally
  and permit collection from another angle.
- Ballad reward retries distinguish a busy desktop before dispatch from
  an ambiguous timeout. Respect ownership and map generation on completion.
  A late timeout after a confirmed transition is diagnostic only.

- Ballad re-entry uses one monotonic deadline for the first attempt after
  exit. Both the desktop tick and the recovery callback share it. The
  `reentry_delay_ms` range defaults to 7000–9000. A lost status cannot
  authorize entry. Initial login and confirmation retries have separate timers.
- The last one or two visible ships take priority over detours. Preserve
  pickups on the intercept and respect target acquisition and switch delays.
  Keep the original pickup corridor for clusters. Validate the final marker
  after rounding and before crossing a pickup disk.

- Game HP and maximum are independent fields owned by the current login.
  Keep them across harbor transitions, clear them on every login, and never
  manufacture a full heal from a desktop sample. The runtime checks missing
  fields every second. Status polling continues without a local player ID.
  Ballad completion accepts fresh health only for its own map generation and
  binding. Recheck it before running a queued desktop entry callback.

- Autopilot activation and its revision belong to one game connection.
  `RelayState.runtime_profile` overlays that connection's explicit choice
  for initial configuration, group edits, rollback and status. Persist timing
  preferences only. Ignore legacy saved activation. A new desktop binding
  sends its complete local snapshot even when disabled. Check the launched
  game's local connection before adopting a replacement VPS session.
- Autopilot shortcuts use `BindSystem` and the existing start/stop
  methods. `ConfirmedIndicators` distinguishes a pending request, a matching
  VPS confirmation and local mode. The shortcut is a desktop preference.
  A hold must only release its own activation. Always mode is switch-only.
  Changing this preference must never start automation on another device.

- The frozen Windows client uses one asynchronous Raw Input receiver in
  `desktop_mouse.py` for keyboard shortcuts and all five mouse buttons.
  Leave native input delivery intact. Do not reinstall synchronous hooks
  on failure. Retry registration and release any outstanding holds.
- `ballad_completion.py` coordinates reward confirmation from controller
  ticks and fresh status snapshots. Keep a single dialog action in flight.
  Only a map transition confirms exit. Reuse the existing UI callbacks.

- The chart status retains the 4096-cell window for .43. Larger charts add
  a 200 x 200 bitmap for .44. The UI caches its water layer and moves the
  ship marker independently. Keep the recent cells as a fallback if the
  bitmap is missing or malformed. Never ship per-player chart data.
- Group insertion and removal must persist before changing active switches
  or submitting a new layout. A release must never target a replacement
  row at the original index.

- Snowy Ballad keeps per-owner destination evidence in `ballad_chart.py`.
  The planner owns steering and pickup decisions. `TurnClock` compares
  motion against confirmed leg origins in `ballad_tactics.py`. The client
  displays observed cells from existing status snapshots. Do not introduce
  fixed island boundaries or infer a pickup from a predicted entry alone.

- A held or queued key belongs to a group row. Preserve row identity on
  save and drag. Resolve its current index on the UI thread. A successful
  list edit supersedes old index-based requests and publishes the remapped
  active set. Only apply confirmations from the matching session and list
  revision. A fresh runtime restores toggles and permanent groups only.
  Bind ownership and the layout barrier live in `bind_system.py`, with
  reply filtering in `client_control.py`. Test saving and moving together
  with two held keys, delayed replies, failed storage and a new connection.

- The top group has strict priority. Check readiness in list order before
  dispatch, including after the scheduled wait. An interrupted group stays
  armed and restarts at row one. Skip unavailable actions and apply the
  configured remaining-effect threshold. Never interrupt an in-flight write.
- A confirmed list revision scopes independent per-index switches. Stop and
  reorder fence older switches. The host can issue a release while a press
  awaits its reply. Never poll for status before a bound switch. Keep the
  session, revision and pending intent distinct from the last observed state.
  Reconcile ambiguous results only against fresh, matching observations.

- The VPS owns Snowy Ballad timings and route parameters. Change the
  deployed defaults in autopilot_settings.py. relay_state.server_ballad_policy
  accepts only enabled and mode from a desktop. The same policy applies
  on reconnect and initial status, including for legacy profile snapshots.
  The desktop adopts the policy in memory on matching status and ACKs.
  Retain legacy disk preferences for rollback without applying them.
- Active edits publish on the next UI turn. A lost control response can be
  reconciled using a fresh status for the same session and feature revision.
  Recovery must never enable a completed or released action.
- Repair HP reconciliation uses a uniquely matched local player even before
  the finisher has bound a player. Keep authoritative HP on the server.
- Arena settings retain an ongoing episode and its send timestamps. A new
  action list takes effect on the next episode. Confirmed activation without
  an impact result cannot consume the same step twice.
- Control logs record known operations, numeric revisions, elapsed time and
  bounded outcomes. Keep request contents and authorization out of logs.

- ArenaSeries gates casts and counters on own stun, independently of target
  protection. A confirmed stun waits for removal. A stun refusal alone waits
  at most one configured result timeout for the effect notification.
  Action deadlines continue to use original send times.
- Snowy patrol defaults to 150 to 300 units, capped at 240 in combat. The previous implicit
  route limit is retained separately in `route_radius` so idle range edits
  cannot shrink the combat or loot area. `ballad_tactics.py` is required on VPS.
- canvas views, host bindings/status, persistence, control HTTP, relay state,
  control routing and game-session lifecycle have separate modules;
- settings edits remain pending until their actual Future completes;
- group configuration, group activation, repair, finisher and arena control
  writes carry independent revisions and a concrete game-session binding;
- the server rejects an obsolete session and ignores an older configuration;
- desired, pending, confirmed, failed and stale UI states are distinct;
- profile and UI saves use checked atomic replacement and preserve unknown
  compatible fields;
- the product and updater retain one visible EXE. Transitional files live
  under `config/updates`, never beside the launcher.
- Snowy Ballad execution has revisioned client/VPS ownership. An ambiguous
  control timeout keeps the local packet path blocked and repeats the complete
  idempotent snapshot until status or a reply confirms one owner;
- the VPS Snowy planner keeps authoritative NPC, chest, movement, attempt and
  target state. Attack and movement are independent, and their deadlines are
  anchored to the actual game-socket write;
- Snowy movement uses observed 250 ms movement phases, short central steering
  legs and bounded route variation. Missing movement confirmation changes the
  retry phase instead of repeating forever on one rejected slot;
- Snowy Ballad has one adaptive policy. Old `loot_map` profiles normalize to
  the compatible `fast_center` key. The server predicts turn position from
  the observed phase. Necessary turns take priority over optional refreshes.
  The cost of returning to center falls as the map and wave progress.
- Route decisions use the observed 36-unit pickup radius, keep an accepted
  useful leg until its end, insert newly discovered chests into future route
  positions and defer a missed lone chest before considering a reversal;
- the decoded bonus-result record stops VPS actions and transfers reward-dialog
  handling to the existing desktop completion and reentry flow;
- explicit finisher rocket rejection can repeat only that rocket even after
  the cannon result closes the one-shot rule. Silence never causes a blind
  consumable retry.

The client compatibility host still assembles ordered source fragments into
one frozen namespace. Feature game-action state machines retain their proven
timing and retry paths. There is not yet one universal end-to-end result type
or game-server deduplication key for every packet action, so do not claim
exactly-once delivery. The target section below is a direction and must not be
presented as completed implementation.

## Client layers

- `bind_system.py` - shared bind parsing, capture and activation semantics.
- `bonus_mode_client.py` - Snowy Ballad map-entry decision and adoption of
  authoritative VPS map/wave/generation state, plus the compatibility local
  execution path used until server ownership is confirmed.
- `autopilot_settings.py` - one validated Snowy settings schema shared by the
  desktop and the VPS.
- `client_popup.py` - bounded, nonblocking cleanup of the optional Qt event
  popup. A UI bridge timeout cannot stall target switching.
- `arena_client.py`, `arena_series.py` - arena configuration and series model.
- `ui_patch.py` connects the legacy host. `ui_bridge.py` publishes display
  snapshots. `fast_ui.py` owns the canvas, focus, input and navigation.
- `ui_layout.py` owns pixel geometry. `ui_widgets.py` owns common controls.
  `ui_shell.py` draws the frame, primary settings and journal.
  `ui_group_views.py`, `ui_arena_views.py` and
  `ui_feature_views.py` draw pages.
  `ui_modules.py` records their import order for the compatibility host.
- `ui_preferences.py` captures the fields owned by the UI. `settings_sync.py`
  coalesces edits and keeps each feature pending until its asynchronous
  publication completes. `client_control.RemoteRevisions` tracks the separate
  remote revision streams.
- `confirmed_indicators.py` owns freshness of the displayed state. A status
  older than two seconds is unconfirmed. The connection has a separate
  eight-second grace period. `PanelReads` in `client_control.py` discards
  catalog reads after four seconds and invalidates them on owner changes.
- `client_control.py` - control API transport. It must not own feature policy.
- `auto_update.py` - the single-EXE updater. Its replacement contract is part
  of the product and must be preserved.
- `build_patched_exe.py`, `build_distribution.py` - deterministic packaging
  from the verified base executable.

The build currently concatenates selected client modules into the frozen patch
archive. Source boundaries and tests are still authoritative: do not rely on
concatenation to access another feature's private state.

## Server layers

- `server.py` is the composition root and listener lifecycle.
- `relay_session.py` owns one game connection, framing and cleanup.
- `relay_control.py` owns authenticated control routing and session-bound,
  revisioned configuration transactions.
- `relay_state.py` owns profiles, persistence health and reconnect backoff.
- `command_gateway.py` is the common serialized write boundary to the game.
- `control_http.py` bounds incoming header, body and response drain time
  separately. These limits do not set any gameplay timeout.
- `profile_store.py` loads version 1 profiles. It isolates malformed records
  and preserves unknown data on unedited groups. Status reads never commit
  files. A write failure must not block a local stop operation.
- `server_events.py` - dispatch of decoded game records to feature modules.
- `server_runtime.py` - orchestration of server-side feature controllers.
- `map_state.py` - passive parser and state updater for map and Snowy Ballad
  wave records. It never issues commands.
- `server_autopilot.py` - pure authoritative Snowy world model and planner.
- `ballad_tactics.py` - required planner dependency for stationary opponents,
  pickup detours and shoreline coverage. Deploy together with the planner.
  Keep estimates separate from confirmed chest and NPC state.
  It owns target selection, range approach, central combat routing, full-map
  loot, patrol, route confirmation and attempt generation. It has no sockets,
  HTTP or UI imports.
- `auto_repair.py` - repair state machine.
- `repair_distance.py` - repair distance/timing policy.
- `group_controller.py`, `group_protocol.py` - group scheduling and protocol.
- `arena.py` - arena runtime series behavior.
- `finisher.py` - finisher behavior and the session-local rocket result state
  which survives completion of the parallel cannon step.

## Persistence contract

Each owner loads one `SettingsStore` from `settings_store.py`. Invalid JSON
or an unsupported root disables writes. A successful save stages the bytes
beside the destination, flushes them, checks the previous contents again and
atomically replaces the file. This is a single-writer model. External edits
are detected by comparing bytes. It does not lock out another process between
the last check and replacement.

The desktop logs E70 for read errors, E71 for a conflicting edit, E72 for a
failed write and W73 for an unconfirmed remote save. Use the settings warning
in the window header to open the journal. Keep paths and raw profile data out
of the status response.

## Local regression checks

Run `python -B check_ui_offline.py` from this folder on Windows. The separate
test process uses Tk fixtures, synthetic status records, mock handlers and
temporary directories. Its Python audit hook exists only in that process.
Application startup never imports the test runner. This subset excludes the
Windows executable replacement test and all live services.

See [LOCAL_REVIEW.md](LOCAL_REVIEW.md) for the scope of the last comparison.
See [OPEN_DECISIONS.md](OPEN_DECISIONS.md) for deliberately excluded policy
choices which cannot be resolved safely from the current evidence.
See [AUTOPILOT_ALGORITHM.md](AUTOPILOT_ALGORITHM.md) for the Snowy Ballad
navigation and efficiency contract.

## Feature contract pattern

Each feature should have four explicit edges:

1. validated configuration;
2. authoritative observed game state;
3. a deterministic decision or state transition;
4. an explicit command/result event handled by the shared transport.

Feature code must be testable without a live account. Packet parsing tests use
captured or synthetic byte records. Scheduler tests use a fake clock and fake
sender. UI tests use primitive snapshots instead of live game commands.

## Current isolation guarantees

- Snowy Ballad map detection is owned by `map_state.py`; server execution is
  owned by `server_autopilot.py`, while `bonus_mode_client.py` owns entry and
  the explicitly gated compatibility fallback.
- Repair recovery is owned by `auto_repair.py`; it does not depend on map or
  arena UI state.
- The common bind system owns hotkey interpretation, including mouse buttons
  and two-key combinations.
- Server state is authoritative for execution; the client updates indicators
  optimistically and then reconciles them with VPS status.

## Adding or changing a feature

Start with its behavioral contract and tests. Extend an existing shared module
only when the behavior is truly common. Otherwise add a small feature module
and connect it through one adapter in the UI and one dispatcher in the server.
Do not reach across layers to fix a symptom. If a change requires touching
several unrelated feature modules, stop and define the missing shared contract
before editing them.

## Target architecture (planned, partly implemented)

The target is a modular monolith. The desktop product stays one executable and the VPS stays one
service. Modules communicate through typed commands, events and immutable
configuration snapshots.

```text
PirateStormAutopilot.exe
|
+-- bootstrap/                 composition only
|   +-- client_app             creates modules and adapters
|   +-- feature_catalog        declares installed features
|
+-- core/                      no UI, sockets or feature imports
|   +-- events                 typed observed facts
|   +-- commands               user/runtime intentions
|   +-- revisions              monotonic and idempotent writes
|   +-- clock                  injectable monotonic clock
|   +-- results                accepted/rejected/timeout/missed
|
+-- application/               cross-feature mechanisms
|   +-- bind_router            input -> feature activation intention
|   +-- settings_sync          coalesced live configuration snapshots
|   +-- state_store            desired, pending and confirmed state
|   +-- session_sync           reconnect and authoritative reconciliation
|   +-- command_arbiter        one shared game-action window and ownership
|
+-- features/                  one bounded module per behavior
|   +-- groups                 model + client adapter + server state machine
|   +-- arena                  model + client adapter + server state machine
|   +-- finisher               model + client adapter + server state machine
|   +-- repair                 model + client adapter + server state machine
|   +-- autopilot              navigation and ordinary-map behavior
|   +-- snowy_ballad           map/wave state and bonus-map policy
|
+-- adapters/                  replaceable external boundaries
    +-- ui_canvas              renders state and emits commands only
    +-- vps_control            HTTP/control transport
    +-- game_protocol          packet decoder and command encoder
    +-- persistence            config and migrations
    +-- updater                single-EXE verified replacement

ps-game-relay.service
|
+-- session_registry           authoritative UID/session ownership
+-- feature_runtime_manager    one runtime set per game session
+-- game_protocol adapter      bytes <-> typed events/commands
+-- control_api adapter        versioned configuration and activation API
+-- structured diagnostics    correlation ID and reason for every decision
```

### Dependency rule

Dependencies point inward. `core` imports nothing from the application,
features or adapters. A feature imports `core` and its own package only.
`application` coordinates feature contracts but contains no packet offsets and
no Tk/Qt code. Adapters may import application ports, never another adapter.
Only `bootstrap` is allowed to construct concrete adapters and features.

No feature may call another feature directly. When arena must block a manual
command, both use `command_arbiter`; arena does not import the bind router. When
repair needs HP, it consumes a typed health event; it does not parse a frame.

### State ownership

- The UI owns draft text only.
- The client state store owns desired, pending and confirmed presentation state.
- The VPS owns execution state for groups, arena, finisher and repair.
- The game protocol adapter owns decoded world facts, not feature decisions.
- Every configuration update is a complete validated feature snapshot with a
  monotonically increasing revision. Applying settings never toggles activation.
- Every activation command has a correlation ID and is idempotent. A repeated
  request cannot apply an action twice merely because a response was delayed.

### Bind lifecycle

```text
keyboard/mouse event
  -> input adapter normalizes key or ordered two-key chord
  -> bind router resolves exactly one registered feature
  -> feature activation policy computes desired state
  -> state store immediately shows desired/pending state
  -> VPS receives activation revision
  -> confirmed or rejected state reconciles the indicator
```

Master permission and current activation are different fields. A hotkey can
change activation but can never change master permission. New features register
a descriptor with the bind router rather than implementing a listener.

### Live-settings lifecycle

```text
UI edit
  -> feature validates a complete configuration snapshot
  -> local persistence commits it
  -> settings_sync coalesces rapid edits per feature
  -> VPS atomically accepts a newer configuration revision
  -> running feature keeps its activation and uses the new configuration
  -> returned effective revision reconciles client state
```

Edits to one feature never cancel another feature's pending write. An inactive
feature stores settings but is not activated. Reconnect sends the latest full
snapshot, so missing intermediate edits are harmless.

### Game action lifecycle

All orders and items go through one `command_arbiter`. It knows the shared
cooldown window, feature priority and manual-command blocking. Feature state
machines ask it to send an action and receive one of four explicit results:
accepted, rejected, timed out or applied-but-missed. Repair-specific delays,
arena sequencing and finisher ordering remain inside their feature modules.

Every command carries `command_id`, `session_id`, `feature`, `attempt`,
`sent_at_mono` and an absolute response deadline. The gateway records the
outgoing packet before waiting for a result. A late reply is matched to its
original command for diagnostics but cannot complete or repeat a newer step.
Session replacement cancels every pending command from the old session.

Transport failure and game outcome are different:

| Result | Shared meaning | Feature decision |
| --- | --- | --- |
| `accepted` | game confirmed the command | advance from the outgoing send time |
| `rejected` | explicit game rejection | apply that feature's configured retry policy |
| `timeout` | no matching result before deadline | retry only if the command is safe and attempts remain |
| `disconnected` | game or VPS session disappeared | cancel, reconcile after reconnect |
| `session_changed` | reply belongs to an obsolete ship/session | ignore and never retry in the new session |
| `missed` | command was accepted but its target effect did not occur | feature-specific next step, never an acceptance retry |

Timeout values are policy defaults, not scattered constants. A feature may
override the response deadline only in its validated configuration. Retries
reuse the logical command ID with a higher attempt number, so diagnostics can
group them and deduplication can prevent a delayed response from causing a
second application. Exhausted retries produce a terminal result and release
all reservations. No state machine may wait forever for a packet.

The client-to-VPS control API follows the same rule. Requests have a bounded
deadline and an idempotency key. A timeout leaves the UI in an explicit
unconfirmed state, then status reconciliation decides the truth; it never
blindly flips the local switch back and never assumes that timeout means the
VPS did not apply the request.

### UI layout contract

Canvas pages use shared layout primitives for cards, rows, switches, fields and
spacing. Controls are positioned from row bounds, never from unrelated magic
offsets. Geometry tests cover 100%, 125%, 150% and 200% Windows scaling. An
offline visual audit renders every page at supported minimum and normal sizes;
it performs no login or game request.

## Migration plan from the verified release

The migration is incremental and every step must remain releasable:

1. Keep `2026.12.31.33` as the published behavior baseline.
2. Introduce pure contracts, layout primitives and live-settings coordination
   behind the existing public methods.
3. Move the bind router and state/revision handling behind compatibility
   adapters; compare old and new decisions in tests.
4. Introduce the shared server command arbiter without moving feature policy.
5. Move one feature at a time: repair, finisher, arena, groups, Snowy Ballad,
   then ordinary autopilot. Run the entire regression suite after each move.
6. Convert the UI bridge into commands and snapshots only, then split canvas
   pages without changing their appearance or handlers.
7. Remove compatibility wrappers only in a separate cleanup release after all
   callers and migration tests use the new contracts.

A step is not complete merely because unit tests pass. It must also pass the
full regression suite, offline UI geometry/visual audit, frozen-EXE inspection,
update transition from the currently published EXE, and VPS restart/status
checks. No live game command is part of automated verification.
