# Development process

These rules apply to all work in this repository, including features, bug fixes,
refactors, configuration, tests, and documentation changes.

## Before changing files

1. Inspect the relevant current implementation, tests, and project documentation.
   Trace the existing flow and identify the code that will be affected.
2. Explain the current behavior and the requested outcome to the user.
3. Propose how the change will work. Include reasonable alternatives, their
   tradeoffs, and a recommendation.
4. Give a code-level implementation plan: the files or components to change,
   the key functions, interfaces, data flow, or schema changes, and the order of
   work. Explain how the feature will be achieved in the existing architecture.
5. Describe how the result will be verified, including relevant tests and any
   material risks or open questions.
6. Wait for the user's explicit agreement on the approach before editing files.
   A request to add or fix something is not, by itself, approval to implement it.

For routine fixes and small changes, keep the explanation and plan brief, but
still inspect the relevant code and wait for explicit agreement before editing.
Read-only investigation and discussion may proceed without approval.

## During implementation

- Implement only the agreed scope. If investigation reveals a material change to
  the approach, affected areas, or tradeoffs, explain it and get agreement before
  continuing with that change.
- After substantial code changes and relevant checks, delegate a read-only
  review to the project `reviewer` subagent. Assess its findings, fix issues
  within the agreed scope, and obtain agreement before material scope changes.
  Include the review outcome in the implementation handoff. This does not
  apply to read-only work or small documentation-only edits.
- After implementation, summarize what changed, how it was verified, and any
  remaining limitations or risks.

Agreement must follow the explanation and plan for the specific change. Do not
treat the initial feature or fix request as that agreement.

## Environment files

- Agents must never inspect, read, write, or modify `.env` files or their
  variants, including `.env.local` and `.env.production`. Do not use scripts,
  commands, or tools to reveal their contents or extract secrets for inspection.
- Application code and runners may load `.env` normally for runtime
  configuration, including when agents run them. Keep secrets out of agent
  outputs, logs, error messages, and recordings.
- Only update `.env.example` when environment configuration changes are
  needed. Use placeholders for secrets.
- Tell the user exactly which variables they need to add or change themselves
  in their local environment file.

## Tests and external services

Use a virtual environment when writing or running Python tests. Mock all
external API calls in tests; tests must not contact live services. Use a mock
Geoapify provider for location tests until a Geoapify API key is supplied.
Documented response shapes may be used to build mock fixtures, but do not
claim that mocked results verify Geoapify's live place coverage.

## Location documentation

Update `docs/location-resolution-code-plan.md` incrementally as code-level
decisions for the location feature are agreed. Record proposed changes to the
root README's documentation section in the ignored
`docs/docs-to-readme-todo.md` file. Keep those README changes deferred until
the feature has a working, verified implementation.
