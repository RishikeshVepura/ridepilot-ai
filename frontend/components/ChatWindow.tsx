"use client";

/**
 * ChatWindow — the top-level surface that brings chat, live ride cards, and
 * booking/ride status together.
 *
 * State ownership:
 *   - useChat owns the transcript and the POST /api/chat/message turn (token
 *     streaming for the assistant reply).
 *   - useSessionStream owns the GET server-push stream and is the single source
 *     of truth for non-token state: ride cards (quote_snapshot) and booking/ride
 *     status. It opens automatically once
 *     useChat has a chat_session_id. See useSessionStream for why these are kept
 *     on separate paths (avoids double-applying events that can arrive on both
 *     streams).
 *
 * Voice (Requirement 8.2): ChatWindow is where text-to-speech is wired, because
 * it observes exactly the things worth speaking:
 *   - an assistant reply, once it finishes streaming (streaming true → false);
 *   - each new `ride_status` milestone (Requirement 6.3).
 * We speak the final, fully-assembled text per message — never partial tokens —
 * and dedupe by message id so nothing is spoken twice. Voice is off by default
 * and gated behind the header toggle (which doubles as the user gesture
 * browsers require before audio can play).
 */

import { useEffect, useRef, useState } from "react";

import { approvalUrl } from "@/lib/config";
import type { ApprovalRequestEvent, LocationCandidate, ServerEvent } from "@/lib/types";
import { useChat } from "@/hooks/useChat";
import { useTripLocations } from "@/hooks/useTripLocations";
import { useSessionStream } from "@/hooks/useSessionStream";
import { useSpeechSynthesis } from "@/hooks/useSpeechSynthesis";
import { ChatInput } from "./ChatInput";
import { BookingApprovalCard } from "./BookingApprovalCard";
import { MessageList } from "./MessageList";
import { RideCards } from "./RideCards";
import { RideStatusPanel } from "./RideStatusPanel";
import { RouteMap } from "./RouteMap";
import { LocationCandidateCards } from "./LocationCandidateCards";
import { TripLocationPanel } from "./TripLocationPanel";

export function ChatWindow() {
  const [locationOpen, setLocationOpen] = useState(false);
  const openMapButton = useRef<HTMLButtonElement>(null);
  const closeMapButton = useRef<HTMLButtonElement>(null);
  function closeLocations() {
    setLocationOpen(false);
    openMapButton.current?.focus();
  }
  useEffect(() => {
    if (locationOpen && window.matchMedia("(max-width: 880px)").matches) {
      closeMapButton.current?.focus();
    }
  }, [locationOpen]);
  const [focused, setFocused] = useState<LocationCandidate | null>(null);
  const postEvent = useRef<(event: ServerEvent) => void>();
  const [approval, setApproval] = useState<ApprovalRequestEvent | null>(null);
  const [approvalBusy, setApprovalBusy] = useState(false);
  const [approvalError, setApprovalError] = useState<string | null>(null);
  const {
    messages,
    isStreaming,
    chatSessionId,
    userId,
    sendMessage,
    appendAssistantMessage,
    applyActivity,
    receiveActionReply, ensureSession, restoreMessages,
    error,
  } = useChat({
    onEvent: event => postEvent.current?.(event),
  });
  const handleActionEvent = (event: ServerEvent) => {
    if (event.type === "approval_request") setApproval(event);
    if (event.type === "agent_step") applyActivity(event);
    if (event.type === "token") receiveActionReply(event);
    if (event.type === "trip_locations") locations.applySnapshot(event.trip_locations);
  };
  const locations = useTripLocations(chatSessionId, userId, ensureSession, handleActionEvent, restoreMessages);
  postEvent.current = event => {
    if (event.type === "approval_request") setApproval(event);
    if (event.type === "trip_locations") locations.applySnapshot(event.trip_locations);
    if (event.type === "done") void locations.refresh().catch(() => undefined);
  };
  const candidateGroups = (["pickup", "dropoff"] as const).flatMap(role => {
    const point = locations.draft?.[role];
    return point?.status === "AWAITING_SELECTION" && point.candidates.length ? [{ role, point }] : [];
  });
  const choiceCards = candidateGroups.map(({ role, point }) => ({
    messageId: point.last_presented_message_id,
    content: <LocationCandidateCards key={role} role={role} candidates={point.candidates}
      focused={focused?.candidate_id ?? null} busy={locations.busy || isStreaming}
      onFocus={candidate => { setFocused(candidate); setLocationOpen(true); }}
      onChoose={candidate => void locations.submit({ type: "select_candidate", role, candidate_id: candidate.candidate_id })} />,
  }));
  const currentFocus = candidateGroups.some(({ point }) => point.candidates.some(candidate =>
    candidate.candidate_id === focused?.candidate_id)) ? focused : null;


  useEffect(() => {
    // Discard approval data saved by older builds when starting a new chat.
    window.localStorage.removeItem("ridepilot_pending_approval");
  }, []);

  async function decideApproval(decision: "APPROVED" | "DENIED") {
    if (!approval || approvalBusy || isStreaming) return;
    setApprovalBusy(true);
    setApprovalError(null);
    try {
      const response = await fetch(
        `${approvalUrl(approval.request_id)}/decision`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            capability_token: approval.capability_token,
            decision,
          }),
        },
      );
      if (!response.ok) {
        throw new Error("Could not complete your decision. Please try again.");
      }
      const result = (await response.json()) as {
        request_id: string;
        reply: string;
        status: string;
        booking?: { status: string };
      };
      if (approval.turn_id && approval.step_id) {
        applyActivity({
          type: "agent_step", turn_id: approval.turn_id,
          step_id: approval.step_id,
          sequence: (approval.activity_sequence ?? 1) + 1,
          kind: "tool", action: "confirm_booking",
          label: "Booking approval",
          status: result.status === "DENIED" ? "declined"
            : result.status === "EXPIRED" ? "failed"
            : result.booking?.status === "CONFIRMED" ? "completed"
            : "waiting_for_approval",
        });
      }
      setApproval(null);
      appendAssistantMessage(`approval_${result.request_id}`, result.reply);
    } catch (err) {
      setApprovalError(
        err instanceof Error ? err.message : "Could not record your decision.",
      );
    } finally {
      setApprovalBusy(false);
    }
  }

  const {
    rideCards,
    rideStatuses,
    booking,
    route,
    isBooked,
  } = useSessionStream(userId, chatSessionId, locations.draft?.confirmed_version,
    handleActionEvent, () => {
      void restoreMessages();
      void locations.refresh().catch(() => undefined);
      void locations.recover().catch(() => undefined);
    });

  const {
    isSupported: voiceSupported,
    enabled: voiceEnabled,
    toggle: toggleVoice,
    speak,
  } = useSpeechSynthesis();

  // Ids we've already handed to TTS, so re-renders never re-speak. Items are
  // recorded here even while voice is OFF (speak() no-ops), which means turning
  // voice ON only speaks things that happen AFTERWARD — never the backlog.
  const spokenRef = useRef<Set<string>>(new Set());

  // Speak each assistant reply once it has finished streaming.
  useEffect(() => {
    for (const m of messages) {
      const presentationId = m.presentationId ?? m.id;
      if (
        m.role === "assistant" &&
        m.streaming === false &&
        m.content.trim().length > 0 &&
        !m.restored &&
        !spokenRef.current.has(presentationId)
      ) {
        spokenRef.current.add(presentationId);
        speak(m.content);
      }
    }
  }, [messages, speak]);

  // Speak each new ride milestone.
  useEffect(() => {
    for (const s of rideStatuses) {
      if (!spokenRef.current.has(s.id)) {
        spokenRef.current.add(s.id);
        speak(s.message);
      }
    }
  }, [rideStatuses, speak]);

  const hasUpdates = rideCards.length > 0 || booking !== null || rideStatuses.length > 0 || route !== null;

  return (
    <div className="app">
      <section className="chat-pane">
        <header className="chat__header">
          <div className="chat__brand">
            <span className="chat__logo" aria-hidden="true">
              🚗
            </span>
            <div>
              <h1 className="chat__title">RidePilot AI</h1>
              <p className="chat__subtitle">
                Your AI ride assistant
                {chatSessionId ? (
                  <span className="chat__session"> · session active</span>
                ) : null}
              </p>
            </div>
          </div>

          {voiceSupported ? (
            <button
              type="button"
              className={`chat__voice-toggle${
                voiceEnabled ? " chat__voice-toggle--on" : ""
              }`}
              onClick={toggleVoice}
              aria-pressed={voiceEnabled}
              aria-label={
                voiceEnabled
                  ? "Turn voice responses off"
                  : "Turn voice responses on"
              }
              title={
                voiceEnabled
                  ? "Voice responses on — click to mute"
                  : "Voice responses off — click to hear replies"
              }
            >
              <span aria-hidden="true">{voiceEnabled ? "🔊" : "🔇"}</span>
              <span className="chat__voice-label">
                {voiceEnabled ? "Voice on" : "Voice off"}
              </span>
            </button>
          ) : null}
        </header>

        <button type="button" className="mobile-location-toggle" ref={openMapButton}
          aria-expanded={locationOpen} aria-controls="location-review" onClick={() => setLocationOpen(open => !open)}>
          {locationOpen ? "Hide locations" : "Review locations"}
        </button>
        <MessageList messages={messages} choices={choiceCards} approvalTurnId={approval?.turn_id} approvalCard={approval ? (
          <BookingApprovalCard
            approval={approval}
            busy={approvalBusy}
            disabled={isStreaming}
            error={approvalError}
            onDecision={(decision) => void decideApproval(decision)}
          />
        ) : null} />

        {error ? (
          <div className="chat__error" role="alert">
            {error}
          </div>
        ) : null}

        <ChatInput
          onSend={(text) => void sendMessage(text)}
          disabled={isStreaming || locations.busy}
        />
      </section>

      <aside
        className="side-pane side-pane--visible location-side-pane"
      >
        <div className="side-pane__title">
          Pickup &amp; drop-off
        </div>

        <div className="side-pane__content">
          <div id="location-review" className={locationOpen ? "location-review location-review--open" : "location-review"}
            onKeyDown={event => { if (event.key === "Escape" && locationOpen) closeLocations(); }}>
            <button type="button" className="mobile-location-toggle" ref={closeMapButton} onClick={closeLocations}>Close map</button>
            <TripLocationPanel draft={locations.draft} focused={currentFocus} busy={locations.busy}
              chatBusy={isStreaming} notice={locations.notice} onAction={locations.submit} onFocus={setFocused}
              onRetry={locations.failed?.result_version === locations.draft?.version && locations.failed
                ? () => void locations.resume() : undefined} />
          </div>
          {hasUpdates && <h2 className="ride-options-heading">{isBooked ? "Your ride" : "Ride options"}</h2>}
          <RouteMap route={route} />
          {/* Ride cards are only useful while comparing options.
              Once a booking is created they fade out — only the map stays. */}
          {!isBooked && <RideCards cards={rideCards} />}
          <RideStatusPanel booking={booking} rideStatuses={rideStatuses} />
        </div>
      </aside>
    </div>
  );
}
