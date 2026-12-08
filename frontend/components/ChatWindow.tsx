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
import type { ApprovalRequestEvent } from "@/lib/types";
import { useChat } from "@/hooks/useChat";
import { useSessionStream } from "@/hooks/useSessionStream";
import { useSpeechSynthesis } from "@/hooks/useSpeechSynthesis";
import { ChatInput } from "./ChatInput";
import { BookingApprovalCard } from "./BookingApprovalCard";
import { MessageList } from "./MessageList";
import { RideCards } from "./RideCards";
import { RideStatusPanel } from "./RideStatusPanel";
import { RouteMap } from "./RouteMap";

export function ChatWindow() {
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
    error,
  } = useChat({
    onEvent: (event) => {
      if (event.type === "approval_request") {
        setApproval(event);
      }
    },
  });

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
  } = useSessionStream(userId, chatSessionId);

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
      if (
        m.role === "assistant" &&
        m.streaming === false &&
        m.content.trim().length > 0 &&
        !spokenRef.current.has(m.id)
      ) {
        spokenRef.current.add(m.id);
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

  const hasUpdates =
    rideCards.length > 0 ||
    booking !== null ||
    rideStatuses.length > 0 ||
    route !== null;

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

        <MessageList messages={messages} approvalTurnId={approval?.turn_id} approvalCard={approval ? (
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
          disabled={isStreaming}
        />
      </section>

      <aside
        className={`side-pane${hasUpdates ? " side-pane--visible" : ""}`}
        aria-hidden={!hasUpdates}
      >
        <div className="side-pane__title">
          {isBooked ? "Your ride" : "Ride options"}
        </div>

        <div className="side-pane__content">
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
