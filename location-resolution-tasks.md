# Pickup and drop-off location implementation tasks

Work through these tasks in order. Give each coding agent its task ID, the
current repository, the approved location documents, and the relevant prior
change. Each task follows `AGENTS.md`: inspect the current code, propose a
file-level plan, get agreement, implement, verify, and leave a short handoff.
Python tests run in a virtual environment and mock every external API call.

## Needs discussion before UI and agent integration

- [ ] Decide how simultaneous actions for one chat session behave across two
  tabs and an in-flight agent search. Cover a pickup pin move while a drop-off
  nearby search is running, stale-version conflicts, whether to discard or
  restart that search, and how each tab explains the changed pickup/drop-off.
  The repository uses one consistent row-lock order to prevent deadlocks, but
  that does not decide which concurrent rider intent should win.
  Agreed for pickup-centered Places searches: compare each pin move with the
  search's original pickup anchor; keep unselected choices within 500 m of that
  anchor (capped at 5% of a smaller configured radius), and mark them stale
  beyond it. A selected drop-off and a rider-stated-city search remain valid.
  A late result beyond the threshold is returned to the agent as stale without
  saving its old candidates. Other tool races and two-tab messaging still need
  decisions in their implementation tasks.

### L0 — Make the approved design available to future agents

- [ ] Review and resolve the remaining proposed decisions in
  `docs/location-resolution-code-plan.md`, then make the approved location
  design, implementation contract, code plan, and current-location guide
  available in Git. They are currently ignored by `.gitignore`. Keep
  `docs/docs-to-readme-todo.md` ignored and defer root README edits until the
  feature works and has been verified.
- **Done when:** a fresh checkout contains the approved design and an agent can
  follow it without this chat history. Record unresolved items in the task
  that owns them rather than silently treating proposals as agreed.

### L1 — Persist pickup and drop-off state

- [x] Add an explicit migration path and the AI Service `trip_locations` and
  `trip_location_actions` tables. Add
  `services/ai-service/models/trip_location_models.py`,
  `repositories/trip_location_repository.py`, and model registration. Implement
  ownership checks, monotonic versions, action IDs, candidate generations,
  selected points, confirmation invalidation, and the confirmed pickup and
  drop-off snapshot. Do not use startup `create_all` as a substitute for
  migrating an existing table.
- **Done when:** repository tests cover version conflicts, stale candidates,
  duplicate actions, confirmation invalidation, and session isolation. The
  migration works on a new database and an existing schema.

### L2 — Build the real Geoapify adapter with mocked tests

- [x] Add `services/ai-service/integrations/geoapify_client.py` with real HTTP
  request construction for Forward Geocoding, Places, city resolution, and
  optional Reverse Geocoding. Normalize documented provider responses into
  bounded internal candidates; validate coordinates and distinguish empty,
  malformed, timeout, rate-limit, and unavailable responses. Keep the key
  server side and out of logs. Make HTTP transport injectable.
- **Done when:** tests run in a virtual environment with mocked HTTP responses
  and assert request parameters and normalized results. They make no live API
  calls. The runtime adapter is capable of using the live Geoapify endpoints
  once a key is configured; live place coverage is not claimed yet.

### L3 — Implement the shared location workflow

- [x] Add `services/ai-service/services/location_service.py` for pickup and
  drop-off searches, saved `NEEDS_DETAIL` queries, candidate selection, GPS,
  manual pins, pin moves, and confirmation. Use a rider-stated city as a search
  constraint; otherwise use a selected pickup's coordinates for a bounded
  nearby venue search. Reverse geocoding may label a pin but cannot change its
  coordinates or constrain the drop-off. Reject broad city/street centroids
  and never auto-select a provider result.
- **Done when:** state and mocked-provider tests cover missing detail followed
  by a city answer, nearby matches across city lines, explicit-city priority,
  stale search responses, pin edits, and no-match/error recovery.

### L4 — Connect the workflow to the agent

- [x] Add the four semantic tools in `tools/location.py` and register them:
  `search_location`, `provide_location_detail`,
  `select_location_candidate`, and `confirm_pickup_dropoff`. Update
  `agent/tool_executor.py`, `agent/ride_state.py`, turn context, and the short
  system-prompt rule. Extend `request_human_input` with a typed purpose and
  bind a pickup/drop-off confirmation question to its saved message ID and
  trip-location version. Keep Geoapify categories and provider IDs out of
  model arguments.
- **Done when:** agent tests show saved-query resumption, numbered choice
  validation, an unrelated “yes” being rejected, and the latest saved pickup
  and drop-off being visible on every turn.

### L4.5 — Build reusable agent steering before L5

- [x] Design and implement a durable, typed backend steer event and an
  in-memory inbox for delivery to an active `AgentLoop`. The generic mechanism
  checks for pending events after tool results, before the next model call,
  and before returning a final reply. A domain handler loads authoritative
  state and builds the trusted message; the loop itself does not interpret
  pickup, drop-off, booking, or other domain payloads. Keep completed tool
  results in the transcript. Coordinate event delivery with turn closure so
  a caller can start a new action turn when no active loop accepts the steer.
  Persist before delivery; define safe redelivery for pending or abandoned
  events without automatically repeating side-effectful tool chains. L5 will
  be the first producer, connecting location UI actions and its 500 m nearby
  search policy to this generic mechanism.
- **Done when:** tests cover a steer arriving during a model request or tool
  call, before a final reply, after turn closure, and after a worker crash.
  No event is lost at the close boundary; redelivery follows its declared
  safety policy. L4.5 uses a delivery receipt that resolves only after
  persistence or turn closure. Pending and expired safe events are reclaimed
  on the next active turn; L5 adds the first production producer and automatic
  action turns.

### L5 — Expose trip-location actions and restore agent replies

- **Status:** Backend code and focused tests are written. Final verification is
  deferred at the user's request, so this task remains unchecked.
- [ ] Add `api/trip_location_routes.py` and
  `schemas/trip_location_schemas.py`; extend chat routes and `ChatService` for
  early session creation, draft/message reads, versioned UI actions, draft
  SSE updates, and agent continuation after candidate selection. Save a UI
  action before starting its agent turn; do not create a fake rider message.
  A browser SSE disconnect must not cancel the turn. Restore a completed reply
  from chat history, and allow a retry only for an explicitly failed turn
  while its saved version is still current. Leave AI Service process-crash
  recovery to the [general TODO](todos.md).
- **Done when:** API tests cover ownership, 409 with current state, duplicate
  action IDs, candidate selection starting one turn, ordinary pin/GPS changes
  starting none, a significant pickup move steering a nearby search, browser
  disconnect after commit, and transcript restoration.

### L6 — Gate quotes on confirmed pickup and drop-off

- **Status:** Verified with mocked external APIs and a disposable PostgreSQL
  database. The Quote Service migration preserved legacy rows, and concurrent
  matching requests created one quote session and one creation event.
- [x] Remove model-supplied addresses and `TEST_*` coordinate fallback from
  the rider-facing `create_quote_session` path. Read the exact confirmed
  pickup/drop-off snapshot in AI Service. Add nullable unique
  `source_locations_key` to Quote Service through a migration; return the
  existing matching quote session on retry and reject a mismatched request.
  Recheck the current trip-location version before linking or publishing a
  quote response. Keep booking approval separate.
- **Done when:** cross-service tests prove that unconfirmed or edited points
  cannot create active quotes, the exact saved coordinates are sent, retries
  create one quote session, and a late quote cannot reappear for changed
  pickup/drop-off points.

### L7 — Build the chat, candidate, GPS, and map UI

- **Current session behavior:** Reloading starts a new chat. The browser
  recovers interrupted location replies while the current page stays open.

- **Status:** Implemented. Production build and mocked mobile browser checks
  passed, including marker drag, GPS, stale actions, and reload.
- [x] Add a version-aware `useTripLocations` hook, shared SSE turn reader,
  candidate cards, and an editable pickup/drop-off map. Restore the session
  ID and transcript on reload. Request browser GPS only after a rider gesture;
  show accuracy and optional address label. Link cards to map pins, save pin
  coordinates on `dragend` without an LLM turn, and show **Confirm pickup and
  drop-off** only for the two currently selected points. Keep keyboard access
  and a usable narrow-screen chat/map layout.
- **Done when:** frontend checks cover GPS success/failure, card and numbered
  chat choices, pin movement, stale-version refresh, confirmation
  invalidation, reload, and narrow-screen review. The editable map also draws
  the line between confirmed endpoints. Moving a point clears the line.

### L8 — Verify the full flow with external APIs mocked

- **Status:** Verified through headless Chrome, real local AI and Quote
  services, and disposable migrated PostgreSQL. External model and provider
  boundaries use fixtures. The same run passed 84 existing regression tests.
- [x] Exercise address, venue, current-location, cross-city, correction,
  confirmation, and quote flows through the agent and UI. Mock Geoapify and
  every other external API in automated tests. Verify migrations and targeted
  frontend/backend checks in their project environments. Reconcile the
  implementation documents with observed behavior and record any remaining
  deployment risks.
- **Done when:** the complete pickup/drop-off-to-quote flow works without
  fixed test coordinates and the verification results are recorded in the
  final change or PR.

### L9 — Validate live Geoapify results after a key is supplied

- [ ] Once the implementation is working and a key is intentionally
  configured, run a small representative-query check against the live
  Geoapify endpoints. Inspect addresses, venue branches, city boundaries,
  category coverage, nearby results across city lines, reverse labels, and
  rate-limit behavior. Adjust the category mapping or fallback behavior from
  those observations. This is a separate manual validation step, never part
  of the automated tests.
- [ ] Expand the supported semantic place kinds beyond `restaurant` and
  `shop` after checking representative live results and Geoapify category
  coverage. Update the server-side category mapping, location workflow,
  agent tool schema, and mocked tests. Keep the Forward Geocoding fallback
  for names without a validated kind.
- **Done when:** observed request parameters and sanitized result summaries
  are recorded, the broader kind mapping is implemented and tested, and no key
  or real rider GPS is saved in fixtures or logs.

### L10 — Publish accurate feature documentation

- [ ] After the working feature and live validation are reviewed, use
  `docs/docs-to-readme-todo.md` to update the root README's documentation
  section and feature status. Keep that TODO file ignored.
- **Done when:** README describes what is implemented and verified, with no
  proposed behavior presented as already working.
