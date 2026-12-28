"use client";

/**
 * useSessionStream — owns the server-push side of a chat session (design
 * section 9): the long-lived GET SSE stream at
 * `GET /api/stream/{user_id}/{chat_session_id}`.
 *
 * Why a separate hook (and not useChat's `onEvent`)?
 *   Server-pushed events can arrive on BOTH the POST `/api/chat/message` response
 *   (surfaced via useChat's `onEvent`) AND this dedicated GET stream. This GET
 *   stream is the single source of truth for ride cards and booking/ride status.
 *   useChat remains responsible only for the transcript
 *   (user/assistant `token` text). The two never write the same state.
 *
 * Why `EventSource` (not the fetch-based `parseSSEStream`)?
 *   This endpoint is a plain long-lived GET, which is exactly what the browser
 *   `EventSource` API is for — and it gives us automatic reconnection with
 *   backoff for free. The fetch reader in `lib/sse.ts` exists for the POST
 *   response, whose body cannot be consumed by `EventSource`.
 *
 * Ride-card state:
 *   Cards are held in a Map keyed by `${provider}::${ride_type}`. A
 *   `quote_snapshot` replaces the full set after each on-demand fetch.
 */

import { useEffect, useRef, useState } from "react";

import { sessionStreamUrl } from "@/lib/config";
import type {
  BookingState,
  MapRoute,
  Quote,
  RideCard,
  RideStatusEntry,
  ServerEvent,
} from "@/lib/types";

/** Stable map key for a ride option. */
function cardKey(provider: string, rideType: string): string {
  return `${provider}::${rideType}`;
}

let entryCounter = 0;
/** Process-unique id for status list entries. */
function nextEntryId(prefix: string): string {
  entryCounter += 1;
  return `${prefix}_${Date.now()}_${entryCounter}`;
}

export interface UseSessionStreamResult {
  /** Ride cards from the latest on-demand quote snapshot. */
  rideCards: RideCard[];
  /** Ride milestone timeline, newest last. */
  rideStatuses: RideStatusEntry[];
  /** Current booking state, or null before any booking_update. */
  booking: BookingState | null;
  /** Pickup/dropoff route for the map, or null before any route_map. */
  route: MapRoute | null;
  /** True once a booking has been created — hides ride cards. */
  isBooked: boolean;
  /** True while the EventSource connection is open. */
  connected: boolean;
}

/**
 * Open (and keep open) the per-session server-push stream.
 *
 * @param userId The current user id (from useChat).
 * @param chatSessionId The active chat session id, or null before the first
 *   reply. The stream only opens once this is known, and is torn down and
 *   reopened if it changes.
 */
export function useSessionStream(
  userId: string,
  chatSessionId: string | null,
  confirmedVersion: number | null | undefined,
  onEvent?: (event: ServerEvent) => void,
  onConnect?: () => void,
): UseSessionStreamResult {
  // Cards live in a ref-backed Map; a parallel state list drives rendering.
  const cardsRef = useRef<Map<string, RideCard>>(new Map());
  const [rideCards, setRideCards] = useState<RideCard[]>([]);
  const [rideStatuses, setRideStatuses] = useState<RideStatusEntry[]>([]);
  const [booking, setBooking] = useState<BookingState | null>(null);
  const [route, setRoute] = useState<MapRoute | null>(null);
  const [isBooked, setIsBooked] = useState(false);
  const [connected, setConnected] = useState(false);
  const [cardsVersion, setCardsVersion] = useState<number>();
  const [routeVersion, setRouteVersion] = useState<number>();
  const handlers = useRef({ onEvent, onConnect });
  handlers.current = { onEvent, onConnect };

  /** Publish the current card map to render state (sorted for stable display). */
  const flushCards = () => {
    setRideCards(sortCards([...cardsRef.current.values()]));
  };

  /** Replace the whole card set from a snapshot. */
  const seedFromSnapshot = (quotes: Quote[]) => {
    const now = Date.now();
    const next = new Map<string, RideCard>();
    for (const q of quotes) {
      next.set(cardKey(q.provider, q.ride_type), {
        provider: q.provider,
        ride_type: q.ride_type,
        price: q.price,
        currency: q.currency ?? "USD",
        pickup_eta_minutes: q.pickup_eta_minutes ?? null,
        trip_duration_minutes: q.trip_duration_minutes ?? null,
        available: q.available ?? true,
        updatedAt: now,
      });
    }
    cardsRef.current = next;
    flushCards();
  };

  useEffect(() => {
    // Nothing to stream until the backend has minted a chat session id.
    cardsRef.current.clear();
    setRideCards([]);
    setRoute(null);
    setBooking(null);
    setRideStatuses([]);
    setIsBooked(false);
    if (!chatSessionId) {
      return;
    }

    const url = sessionStreamUrl(userId, chatSessionId);
    const source = new EventSource(url);
    let latestCardsVersion = -1;
    let latestRouteVersion = -1;

    source.onopen = () => {
      setConnected(true);
      handlers.current.onConnect?.();
    };
    source.onerror = () => {
      // EventSource auto-reconnects; reflect the transient drop in the UI.
      setConnected(false);
    };

    source.onmessage = (evt: MessageEvent<string>) => {
      let event: ServerEvent;
      try {
        event = JSON.parse(evt.data) as ServerEvent;
      } catch {
        // Ignore malformed frames rather than tearing down the stream.
        return;
      }
      handlers.current.onEvent?.(event);
      handleEvent(event);
    };

    function handleEvent(event: ServerEvent) {
      switch (event.type) {
        case "quote_snapshot":
          if (event.confirmed_version === undefined || event.confirmed_version < latestCardsVersion) break;
          latestCardsVersion = event.confirmed_version;
          setCardsVersion(event.confirmed_version);
          seedFromSnapshot(event.quotes ?? []);
          break;
        case "booking_update":
          setBooking({
            booking_id: event.booking_id,
            status: event.status,
            updatedAt: Date.now(),
          });
          break;
        case "ride_status":
          setRideStatuses((prev) => [
            ...prev,
            {
              id: nextEntryId("status"),
              booking_id: event.booking_id,
              message: event.message,
              createdAt: Date.now(),
            },
          ]);
          break;
        case "route_map":
          if (event.confirmed_version === undefined || event.confirmed_version < latestRouteVersion) break;
          latestRouteVersion = event.confirmed_version;
          setRouteVersion(event.confirmed_version);
          setRoute({
            pickup: event.pickup,
            dropoff: event.dropoff,
            updatedAt: Date.now(),
          });
          break;
        case "booking_created":
          setIsBooked(true);
          break;
        // token / session_created / done are handled by the POST stream in
        // useChat; ignore them here to keep a single source of truth.
        default:
          break;
      }
    }

    return () => {
      source.close();
      setConnected(false);
    };
    // Re-open only when the target stream changes. The merge helpers close over
    // refs/state setters, which are stable for the component's lifetime.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId, chatSessionId]);

  return {
    rideCards: confirmedVersion != null && cardsVersion === confirmedVersion ? rideCards : [],
    rideStatuses,
    booking,
    route: (confirmedVersion != null && routeVersion === confirmedVersion) || isBooked ? route : null,
    isBooked,
    connected,
  };
}

/** Provider display order for grouped rendering; unknowns sort last. */
const PROVIDER_ORDER: Record<string, number> = {
  uber: 0,
  lyft: 1,
  waymo: 2,
};

/**
 * Stable card ordering: by provider order, then cheapest first, then ride type.
 * Keeps the grid stable across on-demand snapshots.
 */
function sortCards(cards: RideCard[]): RideCard[] {
  return [...cards].sort((a, b) => {
    const pa = PROVIDER_ORDER[a.provider] ?? 99;
    const pb = PROVIDER_ORDER[b.provider] ?? 99;
    if (pa !== pb) {
      return pa - pb || a.provider.localeCompare(b.provider);
    }
    const priceA = a.price ?? Number.POSITIVE_INFINITY;
    const priceB = b.price ?? Number.POSITIVE_INFINITY;
    if (priceA !== priceB) {
      return priceA - priceB;
    }
    return a.ride_type.localeCompare(b.ride_type);
  });
}
