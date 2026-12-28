# TODOs

## Location feature audit fixes

- [ ] Allow a nearby location search to refresh within the same agent turn
  after pickup changes. `AgentLoop` currently retains the original search's
  fingerprint and rejects the required refresh as a repeated action. Include
  the relevant saved location version or search generation in duplicate
  detection for repeatable location searches. Preserve duplicate protection
  for side-effectful tools. Add a regression test using the real agent loop
  with pickup movement during a provider search, and verify that the refreshed
  search executes and presents current candidates.

- [ ] Restore the assistant reply in the tab that initiated a location action
  when another tab's running turn handles its steer. Steering completion
  currently marks the action `COMPLETED` without saving the handling reply's
  message ID. Pass the saved assistant message reference through steering
  completion into the existing `continuation_message_id` field. Keep the
  initiating tab's action tracked until history includes that reply. Add a
  two-tab regression test that verifies one saved reply reaches the initiating
  tab through recovery without starting a duplicate turn. No migration is
  expected for this fix.

## Deferred: agent reply recovery after an AI Service crash

- [ ] Detect a UI-triggered agent reply left `RUNNING` when the AI Service
  process stops before saving the reply. Choose a bounded lease, startup
  reconciliation, or another recovery mechanism when this work is scheduled.
  Preserve the already-saved pickup/drop-off selection, and allow a safe retry
  of only the agent reply when the trip-location version still matches. Do not
  repeat a completed quote or start two replies for the same action. Verify
  process-crash, restart, duplicate-retry, and changed-location cases.

The first location implementation still saves UI actions before agent replies,
keeps the reply running after a browser SSE disconnect, and restores completed
replies from chat history. This TODO is specifically for an AI Service process
crash that leaves a reply marked `RUNNING`.
