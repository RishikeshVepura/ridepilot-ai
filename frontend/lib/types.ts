/**
 * Shared types for the chat domain and the AI Service SSE wire format.
 *
 * The server-pushed event shapes mirror design section 9. Task 7.1 only needs
 * `session_created`, `token`, and `done`, but the full union is declared here so
 * tasks 7.2 (quote/booking updates) and 7.3 (voice) can extend handling without
 * reshaping the types.
 */

/** Who authored a chat message. */
export type ChatRole = "user" | "assistant";

/** A single message rendered in the chat transcript. */
export interface ChatMessage {
  presentationId?: string;
  restored?: boolean;
  /** Client-side stable id (the server does not return per-token message ids). */
  id: string;
  role: ChatRole;
  content: string;
  /** True while assistant tokens are still streaming into this message. */
  streaming?: boolean;
  turnId?: string;
  activity?: AgentStep[];
}

/** Optional GPS coordinate the user can attach as their pickup. */
export interface Location {
  lat: number;
  lng: number;
}

/** Request body for POST /api/chat/message. */
export interface ChatMessageRequest {
  user_id: string;
  /** null on the first message of a conversation; the id thereafter. */
  chat_session_id: string | null;
  message: string;
  location?: Location | null;
}

// --- Quote domain shapes ----------------------------------------------------

/**
 * The three mock providers. Events use lowercase provider keys; we keep the
 * union open to `string` at the wire boundary (see `Quote.provider`) so an
 * unexpected provider can never crash parsing, while this type drives ordering
 * and labelling in the UI.
 */
export type Provider = "uber" | "lyft" | "waymo";

/**
 * A normalized quote as seeded by a `quote_snapshot` event. Mirrors the Quote
 * Service `QuoteOut` shape (design section 10): provider, ride type, price,
 * currency, pickup ETA, trip duration, availability.
 */
export interface Quote {
  /** Stored quote id, when the snapshot carries one. */
  id?: string;
  provider: string;
  ride_type: string;
  price: number;
  currency: string;
  pickup_eta_minutes: number | null;
  trip_duration_minutes: number | null;
  available: boolean;
}

// --- Server-pushed SSE event types (design section 9) -----------------------

export interface SessionCreatedEvent {
  type: "session_created";
  chat_session_id: string;
}

export interface TokenEvent {
  type: "token";
  message_id?: string | null;
  turn_id?: string;
  content: string;
}

export interface DoneEvent {
  type: "done";
}

export interface ApprovalRequestEvent {
  type: "approval_request";
  request_id: string;
  capability_token: string;
  booking_id: string;
  provider: string;
  ride_type: string;
  final_price: number;
  currency: string;
  verification_version: string;
  expires_at: string;
  status: string;
  turn_id?: string;
  step_id?: string;
  activity_sequence?: number;
}

export type AgentStepStatus =
  | "in_progress" | "retrying" | "completed" | "failed"
  | "uncertain" | "skipped" | "waiting_for_input"
  | "waiting_for_approval" | "declined";

export interface AgentStepEvent {
  type: "agent_step";
  turn_id: string;
  step_id: string;
  sequence: number;
  kind: "decision" | "tool";
  action: string | null;
  label: string;
  status: AgentStepStatus;
  attempt?: number;
  max_attempts?: number;
  last_attempt?: { number: number; status: "failed"; detail?: string };
  detail?: string;
}

export interface AgentStep extends AgentStepEvent {
  failedAttempts: Array<{ number: number; detail?: string }>;
}

export interface QuoteSnapshotEvent {
  type: "quote_snapshot";
  confirmed_version?: number;
  /** The full set of normalized quotes used to seed the ride cards. */
  quotes: Quote[];
}

export interface BookingUpdateEvent {
  type: "booking_update";
  booking_id: string;
  status: string;
}

export interface RideStatusEvent {
  type: "ride_status";
  booking_id: string;
  message: string;
}

export interface BookingCreatedEvent {
  type: "booking_created";
  booking_id: string;
}

/** A single map point (pickup or dropoff) carried by a route_map event. */
export interface RoutePoint {
  lat: number;
  lng: number;
  /** Free-form label for the marker popup (e.g. the address). */
  label: string;
}

/**
 * Pickup + dropoff coordinates for the route map, pushed once the quote session
 * is created. Until geocoding exists these are fixed test coordinates, so the
 * same route renders regardless of the typed address.
 */
export interface RouteMapEvent {
  type: "route_map";
  confirmed_version?: number;
  pickup: RoutePoint;
  dropoff: RoutePoint;
}

/** The full union of events that can arrive on either SSE stream. */
export type ServerEvent =
  | SessionCreatedEvent
  | TokenEvent
  | DoneEvent
  | ApprovalRequestEvent
  | QuoteSnapshotEvent
  | BookingUpdateEvent
  | RideStatusEvent
  | RouteMapEvent
  | BookingCreatedEvent
  | AgentStepEvent
  | { type: "trip_locations"; trip_locations: TripLocations }
  | { type: "agent_error"; message: string };

// --- Derived UI state (built from the events above) -------------------------

/**
 * A single ride option as held in the ride-card state. Seeded from a
 * `quote_snapshot` quote. `updatedAt` records the most recent snapshot.
 */
export interface RideCard {
  provider: string;
  ride_type: string;
  /** Price from the most recent fetch, or null when unavailable. */
  price: number | null;
  currency: string;
  pickup_eta_minutes: number | null;
  trip_duration_minutes: number | null;
  available: boolean;
  /** Epoch ms of the most recent snapshot applied to this card. */
  updatedAt: number;
}

/** A ride milestone message for the status timeline (Requirement 6.3). */
export interface RideStatusEntry {
  id: string;
  booking_id: string;
  message: string;
  createdAt: number;
}

/** The current booking lifecycle state reflected in the UI. */
export interface BookingState {
  booking_id: string;
  status: string;
  updatedAt: number;
}

/** The pickup/dropoff route rendered on the map, or null before route_map. */
export interface MapRoute {
  pickup: RoutePoint;
  dropoff: RoutePoint;
  /** Epoch ms the route was received (used to re-fit the map on change). */
  updatedAt: number;
}

export type PointRole = "pickup" | "dropoff";

export interface LocationCandidate extends RoutePoint {
  candidate_id: string;
  ordinal: number;
  generation: number;
}

export interface DraftPoint {
  status: string;
  lat: number | null;
  lng: number | null;
  label: string | null;
  candidates: LocationCandidate[];
  search_generation: number;
  last_presented_message_id: string | null;
  selected_candidate_id: string | null;
  gps_accuracy_m?: number | null;
}

export interface TripLocations {
  chat_session_id: string;
  version: number;
  confirmed_version: number | null;
  status: string;
  pickup: DraftPoint;
  dropoff: DraftPoint;
}

export type LocationAction =
  | { type: "select_candidate"; role: PointRole; candidate_id: string }
  | { type: "place_pin" | "move_pin"; role: PointRole; lat: number; lng: number }
  | { type: "change_point"; role: PointRole }
  | { type: "submit_gps"; role: "pickup"; lat: number; lng: number; accuracy_m: number; captured_at: string }
  | { type: "gps_failed"; role: "pickup"; reason: "PERMISSION_DENIED" | "POSITION_UNAVAILABLE" | "TIMEOUT" }
  | { type: "confirm_pickup_dropoff" };

export interface LocationActionResult {
  trip_locations: TripLocations;
  action: {
    action_id: string;
    result_version: number;
    continuation_status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED" | null;
    continuation_retry_safe: boolean;
    continuation_message_id: string | null;
  };
}
