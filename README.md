# RidePilot AI

An AI-powered ride assistant that helps users confirm pickup and drop-off, compare ride options from simulated providers, and book. The chat accepts text or voice and shows agent progress, maps, ride options, booking approval, and ride status.

## Architecture

Five containers plus PostgreSQL, orchestrated with `docker-compose`.

| Service | Role | Port |
|---|---|---|
| **ai-service** | Runs the LLM tool loop and manages chat, location resolution, booking approvals, and SSE streams. | 8001 |
| **quote-service** | Quote sessions and on-demand parallel provider quotes. | 8002 |
| **booking-service** | Booking lifecycle: create, verify final price, confirm (idempotent), cancel, and ride-status tracking. | 8003 |
| **mock-providers** | Simulated Uber / Lyft / Waymo APIs (in-memory, fluctuating prices). | 8004 |
| **frontend** | Next.js chat UI with streaming, route map, and ride cards. | 3000 |
| **postgres** | Shared database (each service owns its own tables). | 5433 |

### Request flow

```
Browser ── chat messages and trip-location actions ──▶ ai-service
                                                        ├─ address and place lookup ─▶ Geoapify
                                                        ├─ create_quote_session / fetch_quotes / select_quote ─▶ quote-service
                                                        └─ create / verify / confirm booking ─▶ booking-service
Browser ◀── streamed chat replies and per-session updates ── ai-service
```

1. The rider finds pickup and drop-off through chat, browser location, or the editable map. The AI Service saves the selected points, and the rider confirms both before quotes can be created.
2. The agent creates a quote session using the saved coordinates, fetches current prices from the simulated providers via Quote Service, and records the rider's selection there.
3. Booking Service creates the booking and verifies the final price. The rider explicitly approves that verified offer before confirmation. A background worker then polls the simulated provider for ride status.

The LLM requests named tools. AI Service validates and executes those requests using saved trip state and the Geoapify, Quote Service, and Booking Service integrations.

## Tech stack

- **Backend:** Python 3.12, FastAPI, SQLAlchemy 2 (async) + asyncpg, httpx, Pydantic v2, LiteLLM.
- **Frontend:** Next.js 14, React 18, TypeScript, Leaflet / react-leaflet (route map), Web Speech API (voice).
- **Infra:** Docker Compose, PostgreSQL 16.
- **LLM:** LiteLLM connects directly to either the Gemini API or a local Ollama model. A configured model is required for chat turns.

## Backend architecture (layered)

All four backend services follow a layered **Router → Service → Repository** pattern, so HTTP concerns, business logic, and data access stay separated:

```
booking-service/            # (quote-service and mock-providers mirror this layout)
├── main.py                 # app assembly: FastAPI, middleware, lifespan (DB init + workers)
├── api/                    # HTTP layer — thin routers + FastAPI dependency wiring
│   ├── booking_routes.py
│   └── dependencies.py
├── services/               # business logic (BookingService)
├── repositories/           # all database access (BookingRepository)
├── schemas/                # Pydantic request/response models
├── models/                 # SQLAlchemy ORM models
├── db/                     # Database class: engine, session factory, schema bootstrap
├── provider/               # outbound provider client (mock-providers uses a catalog/ instead)
├── workers/                # booking ride tracker
└── core/                   # domain exceptions (mapped to HTTP status codes in the routes)
```

The **ai-service** follows the same layering, with a couple of extra folders for
its agent-specific concerns (it's a hub, not a plain CRUD service):

```
ai-service/
├── main.py                 # app, logging (incl. optional file trace), CORS, lifespan
├── api/                    # HTTP layer
│   ├── chat_routes.py      # chat response and session event streams
│   ├── approval_routes.py  # one-time human approval decision
│   ├── trip_location_routes.py # saved location draft and rider actions
│   ├── event_routes.py     # POST /internal/events consumer
│   └── dependencies.py     # session + service singletons wiring
├── agent/                  # transcript, model/tool loop, and tool executor
├── services/               # chat, location resolution, approvals, booking events
├── tools/                  # registered model tools and validated handlers
├── integrations/           # Geoapify, Quote Service, and Booking Service clients
├── repositories/           # chat, locations, approvals, and agent steering
├── schemas/                # chat, trip-location, and event payloads
├── models/                 # SQLAlchemy ORM models
├── migrations/             # Alembic schema migrations
├── db/                     # Database class
├── infra/                  # EventBus (SSE pub/sub) + StreamPublisher (typed push API)
├── core/                   # logging helpers
└── prompts/system_prompt.md
```

## Project structure

```
ridepilot-ai/
├── services/
│   ├── ai-service/
│   ├── quote-service/
│   ├── booking-service/
│   └── mock-providers/
├── frontend/                    # Next.js + TypeScript
├── scripts/                     # dev helpers (start/stop/reset)
├── docs/                        # observability guide
├── docker-compose.yml           # base Compose services and ports
├── docker-compose.override.yml  # development bind mounts
└── .env.example
```

## Prerequisites

- Docker + Docker Compose.
- (Optional, for a real local model) [Ollama](https://ollama.com) on the host with a tool-calling capable model pulled, e.g. `ollama pull qwen2.5:7b`.

## Quick start

```zsh
cp .env.example .env        # first time only
```

In the root `.env`, set the model provider variables below and add `GEOAPIFY_API_KEY` to enable live address and place lookup. If you change `POSTGRES_USER`, `POSTGRES_PASSWORD`, or `POSTGRES_DB`, update `DATABASE_URL` to match. Start the stack with the development script.

```zsh
./scripts/dev-start.sh
```

The script builds the images, waits for PostgreSQL, applies the AI Service and Quote Service migrations, and starts the stack. Open the UI at http://localhost:3000.

### Choosing how the AI runs

Configure the provider with environment variables only — no code changes:

- **A configured model is required:** without a Gemini key or reachable local Ollama endpoint, chat returns a model-unavailable error.
- **Gemini API:**
  ```
  LLM_PROVIDER=gemini
  GEMINI_API_KEY=<your Gemini API key>
  GEMINI_MODEL=gemini/gemini-3.5-flash-lite
  ```
- **Local Ollama:**
  ```
  LLM_PROVIDER=ollama
  OLLAMA_BASE_URL=http://host.docker.internal:11434
  OLLAMA_MODEL=qwen2.5:7b
  ```
  Pull the model first (`ollama pull qwen2.5:7b`). Choose a model with tool-calling support.

Gemini models are allow-listed. An unsupported `GEMINI_MODEL` value falls back
to `gemini/gemini-3.5-flash-lite`. Gemini 3.5 uses `LLM_TEMPERATURE=1.0`;
keep that default unless you have a tested reason to change it.

## Scripts

| Script | What it does |
|---|---|
| `./scripts/dev-start.sh` | Builds images, applies database migrations, and starts all containers with dev bind mounts |
| `./scripts/dev-stop.sh` | Stops and removes containers (preserves the database volume) |
| `./scripts/dev-reset-db.sh` | Wipes the Postgres volume after confirmation and restarts the database and its clients. Run `./scripts/dev-start.sh` afterward to apply the migrations. |

## Hot reload (dev)

`docker-compose.override.yml` bind-mounts the application source. The backend images run Uvicorn with `--reload`. The frontend image runs the Next.js dev server. Rebuild when dependencies or Dockerfiles change.

Running Compose with just the base file omits the source mounts and still uses the images' development commands. Use `./scripts/dev-start.sh` for a fresh database or after schema changes so both services receive their migrations.

## Service URLs

| Service | URL |
|---|---|
| Frontend | http://localhost:3000 |
| AI Service | http://localhost:8001/health |
| Quote Service | http://localhost:8002/health |
| Booking Service | http://localhost:8003/health |
| Mock Providers | http://localhost:8004/health |
| PostgreSQL | localhost:5433 |

## Key features

- **Streaming chat** — replies stream token by token over Server-Sent Events.
- **Tool-calling agent** — the model drives the flow by calling backend tools (search, fetch, select, book, verify, confirm, cancel); the backend owns all ids, prices, and coordinates.
- **Ride-state grounding** — each turn injects an authoritative "current ride state" summary (pickup/dropoff, status, available options) so the model doesn't re-ask or drift.
- **Pickup and drop-off** — search addresses and venues, use your browser location for pickup, choose search results, or adjust the map pins. Confirm both points to enable quotes.
- **On-demand quotes** — the agent fetches current options for the confirmed pickup and drop-off.
- **Booking approval** — approve the verified offer in chat before the booking is confirmed.
- **Ride-status tracking** — after confirmation, the booking-service polls provider status and records milestones.
- **Maps** — edit pickup and drop-off on the trip map and view the route alongside ride options.
- **Voice** — optional speech input/output in the browser.

## Configuration

All configuration is via `.env` (see `.env.example` for the full annotated list). Notable variables:

| Variable | Purpose |
|---|---|
| `LLM_PROVIDER` | Chooses `gemini` or `ollama`. |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | Gemini credentials and approved model selection. |
| `OLLAMA_BASE_URL` / `OLLAMA_MODEL` | Local Ollama endpoint and model selection. |
| `LLM_MAX_TOKENS` / `LLM_TEMPERATURE` | Per-call output cap and sampling temperature. The service hard-caps output at 256 tokens. |
| `CHAT_CONTEXT_MESSAGE_LIMIT` | How many recent chat messages are replayed into each LLM turn. |
| `AI_MAX_TOOL_ROUNDS` / `AI_MAX_TOOL_CALLS_PER_ROUND` | Bounded agent-turn safety limits. |
| `RIDE_STATUS_POLL_INTERVAL_SECONDS` | Ride-status polling cadence. |
| `GEOAPIFY_API_KEY` | Enables live address and place lookup. |
| `GEOAPIFY_BASE_URL` / `GEOAPIFY_TIMEOUT_SECONDS` | Geoapify API origin and request timeout. |
| `GEOAPIFY_NEARBY_RADIUS_M` / `GEOAPIFY_RESULT_LIMIT` | Nearby search radius and result limit. |
| `TEST_PICKUP_LAT` / `TEST_PICKUP_LNG` / `TEST_DROPOFF_LAT` / `TEST_DROPOFF_LNG` | Legacy booking fallback coordinates. Ride quotes use the saved, confirmed points. |
| `CORS_ALLOW_ORIGINS` | Browser origins allowed to call the AI Service. |
| `LOG_LEVEL` | AI Service log verbosity. |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | Enables structured Langfuse tracing when both are set. |
| `LANGFUSE_BASE_URL` / `LANGFUSE_OTEL_HOST` | Self-hosted Langfuse origin used by the SDK and LiteLLM OTEL exporter. |
| `LANGFUSE_TRACING_ENVIRONMENT` | Environment label attached to Langfuse observations. |
| `OTEL_ENVIRONMENT_NAME` | Matching environment label for LiteLLM OpenTelemetry generations. |
| `USE_OTEL_LITELLM_REQUEST_SPAN` | Gives each streamed LLM call its own generation span. |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | Controls LiteLLM's secondary raw-content span; RidePilot disables it to avoid an incomplete duplicate for streaming calls. |

## Observability

The AI Service logs each turn — the model input, every tool/API call and its result, and the final reply. Set `TRACE_TO_FILE=true` to also tee those logs to a rotating file (default `services/ai-service/logs/ai-service.log`, bind-mounted to the host in dev) for a persistent, greppable trace.

When `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are configured, each live AI turn also produces a structured `ridepilot.ai-turn` trace in Langfuse. It contains one generation for every LiteLLM round and one tool observation for every executed backend tool, including the exact input and output passed through the agent loop. The self-hosted Langfuse URL must be reachable from the `ai-service` container; for an instance published on the host at port 3001, use `http://host.docker.internal:3001` for both `LANGFUSE_BASE_URL` and `LANGFUSE_OTEL_HOST`. Do not append `/api/public/otel` to `LANGFUSE_OTEL_HOST`.

Langfuse is optional: missing credentials disable remote tracing without affecting chat. Both local and Langfuse traces contain full prompts, conversation history, locations, and ride/booking data, so treat them as sensitive debug artifacts.

See [Langfuse observability](docs/langfuse-observability.md) for the complete
trace model, configuration, streaming behavior, shutdown flushing, privacy
considerations, verification checklist, and troubleshooting guide.

```zsh
tail -f services/ai-service/logs/ai-service.log
```

## Documentation

- [Langfuse observability](docs/langfuse-observability.md) — AI turn, LLM
  generation, and tool-call tracing architecture and operations.
- [Pickup and drop-off implementation status](location-resolution-tasks.md) —
  implementation checklist, recorded end-to-end checks with mocked external
  APIs, and remaining work. Live Geoapify validation is pending.
- [Frontend guide](frontend/README.md) — chat behavior, browser features, and
  local frontend development.
