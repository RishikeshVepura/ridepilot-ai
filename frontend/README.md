# RidePilot AI — Frontend

Next.js App Router and TypeScript chat interface for RidePilot AI. The browser
uses AI Service APIs for chat, trip locations, ride options, booking, and status.

## How the chat works

- Chat replies stream over SSE from `POST /api/chat/message`. A per-session
  subscription to `GET /api/stream/{user_id}/{chat_session_id}` delivers updates
  such as ride options, location changes, and ride status.
- Reloading or reopening the page starts a fresh chat. The first message or
  location action creates a session that is reused while the page stays open.
- Select pickup and drop-off from search results or adjust their map pins. You
  can also use your current location for pickup if you grant browser permission.
  Confirm both points to draw a line between them on the same map and request
  quotes. Moving either pin clears the line until you confirm again.
- Compare ride cards, approve a verified booking offer, and follow ride status.
  Speech input and spoken replies are available in browsers that support them.

## Configuration

For local frontend development, use `frontend/.env.local` to override the
defaults below.

| Variable                     | Default                 | Purpose                          |
| ---------------------------- | ----------------------- | -------------------------------- |
| `NEXT_PUBLIC_AI_SERVICE_URL` | `http://localhost:8001` | Base URL of the AI Service       |
| `NEXT_PUBLIC_USER_ID`        | `demo_user`             | Identifier for the current user  |

## Project layout

```
app/            App Router entry (layout, page, global styles)
components/      Presentational chat components
hooks/           chat and session streams, trip-location actions, speech
lib/             config, shared types, SSE stream parser
```

## Running

For the full Docker stack, including database migrations and model and Geoapify
configuration, follow the [root README quick start](../README.md#quick-start).
To run Next.js directly, use Node.js 20 and run the commands below from
`frontend/`.

- `npm ci` — install dependencies from the lockfile
- `npm run dev` — start the dev server on port 3000
- `npm run build` / `npm run start` — production build and serve

The AI Service must be reachable at `NEXT_PUBLIC_AI_SERVICE_URL` for chat to work.
