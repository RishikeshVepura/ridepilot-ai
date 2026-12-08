"use client";

/**
 * useChat — owns the chat conversation state and the POST/stream logic for
 * talking to the AI Service.
 *
 * Responsibilities (task 7.1):
 *   - Hold the transcript of user + assistant messages.
 *   - Track the chat_session_id: null until the first response's
 *     `session_created` event, then reused on every subsequent message so the
 *     backend keeps the same conversation (design section 7).
 *   - POST a message and read the SSE response body incrementally, appending
 *     `token` content to a live assistant message as it streams in, which is
 *     how the AI's cheapest/fastest summary surfaces (Requirement 2.4).
 *
 * It is deliberately decoupled from rendering so tasks 7.2 (ride cards + the GET
 * server-push stream) and 7.3 (voice) can build on the same state: the exposed
 * `userId` / `chatSessionId` are exactly what the GET stream URL needs, and an
 * `onEvent` callback surfaces every parsed server event for future handlers.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { USER_ID, chatMessageUrl } from "@/lib/config";
import { parseSSEStream } from "@/lib/sse";
import type {
  AgentStepEvent,
  ChatMessage,
  ChatMessageRequest,
  Location,
  ServerEvent,
} from "@/lib/types";

let messageCounter = 0;
/** Generate a process-unique id for a transcript message. */
function nextMessageId(prefix: string): string {
  messageCounter += 1;
  return `${prefix}_${Date.now()}_${messageCounter}`;
}

/**
 * Greeting shown when the chat first loads so the transcript isn't empty. It's a
 * static assistant message (stable id, not streamed) — no backend round-trip.
 */
const WELCOME_MESSAGE: ChatMessage = {
  id: "welcome",
  role: "assistant",
  content:
    "Hi! I'm RidePilot, your ride assistant. Tell me where you'd like to " +
    'go — for example, "Find me a ride to the airport" — and I\'ll compare ' +
    "your options across providers.",
  streaming: false,
};

export interface UseChatOptions {
  /**
   * Optional hook into every parsed server event (tokens included). Tasks 7.2 /
   * 7.3 use this to react to quote/booking events and to drive
   * text-to-speech; task 7.1 does not require it.
   */
  onEvent?: (event: ServerEvent) => void;
}

export interface UseChatResult {
  messages: ChatMessage[];
  /** True while a send is in flight (request open or tokens streaming). */
  isStreaming: boolean;
  /** The current chat session id, or null before the first reply. */
  chatSessionId: string | null;
  userId: string;
  /** Last error message, or null. */
  error: string | null;
  /** Send a user message and stream the assistant reply. */
  sendMessage: (text: string, location?: Location | null) => Promise<void>;
  /**
   * Append a standalone (non-streaming) assistant message to the transcript,
   * deduped by id. Can surface ride milestones inline in the chat.
   */
  appendAssistantMessage: (id: string, content: string) => void;
  applyActivity: (event: AgentStepEvent) => void;
}

export function useChat(options: UseChatOptions = {}): UseChatResult {
  const { onEvent } = options;

  const [messages, setMessages] = useState<ChatMessage[]>([WELCOME_MESSAGE]);
  const [isStreaming, setIsStreaming] = useState(false);
  const [chatSessionId, setChatSessionId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Keep the session id in a ref too so concurrent sends read the freshest value
  // without waiting for a re-render.
  const chatSessionIdRef = useRef<string | null>(null);

  useEffect(() => {
    // Clear IDs left by older builds. A page load always starts a new chat.
    window.localStorage.removeItem("ridepilot_chat_session_id");
  }, []);

  /** Append text to a specific assistant message as tokens arrive. */
  const appendToAssistant = useCallback(
    (assistantId: string, chunk: string) => {
      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantId ? { ...m, content: m.content + chunk } : m,
        ),
      );
    },
    [],
  );

  /** Mark an assistant message as no longer streaming. */
  const finalizeAssistant = useCallback((assistantId: string) => {
    setMessages((prev) =>
      prev
        .filter((m) => m.id !== assistantId || m.content.trim().length > 0 || (m.activity?.length ?? 0) > 0)
        .map((m) => m.id === assistantId ? { ...m, streaming: false } : m),
    );
  }, []);

  /**
   * Append a standalone assistant message (e.g. a proactive notification),
   * deduped by id so the same notification can't be inserted twice across
   * re-renders.
   */
  const appendAssistantMessage = useCallback(
    (id: string, content: string) => {
      setMessages((prev) => {
        if (prev.some((m) => m.id === id)) {
          return prev;
        }
        return [
          ...prev,
          { id, role: "assistant", content, streaming: false },
        ];
      });
    },
    [],
  );

  const applyActivity = useCallback((event: AgentStepEvent) => {
    setMessages((previous) => {
      const update = (message: ChatMessage): ChatMessage => {
        const activity = [...(message.activity ?? [])];
        const index = activity.findIndex((step) => step.step_id === event.step_id);
        if (index >= 0 && activity[index].sequence >= event.sequence) return message;
        const failedAttempts = index >= 0 ? [...activity[index].failedAttempts] : [];
        if (event.last_attempt && !failedAttempts.some((a) => a.number === event.last_attempt?.number)) {
          failedAttempts.push({ number: event.last_attempt.number, detail: event.last_attempt.detail });
        }
        const next = { ...event, failedAttempts };
        if (index >= 0) activity[index] = next;
        else activity.push(next);
        return { ...message, turnId: event.turn_id, activity };
      };
      const exact = previous.findIndex((m) => m.turnId === event.turn_id);
      if (exact >= 0) return previous.map((m, i) => i === exact ? update(m) : m);
      const pending = previous.findLastIndex((m) => m.role === "assistant" && m.streaming && !m.turnId);
      if (pending >= 0) return previous.map((m, i) => i === pending ? update(m) : m);
      return [...previous, update({ id: nextMessageId("activity"), role: "assistant", content: "", streaming: false })];
    });
  }, []);

  const sendMessage = useCallback(
    async (text: string, location?: Location | null) => {
      const trimmed = text.trim();
      if (trimmed.length === 0 || isStreaming) {
        return;
      }

      setError(null);
      setIsStreaming(true);

      const userMessage: ChatMessage = {
        id: nextMessageId("user"),
        role: "user",
        content: trimmed,
      };
      const assistantId = nextMessageId("assistant");
      const assistantMessage: ChatMessage = {
        id: assistantId,
        role: "assistant",
        content: "",
        streaming: true,
      };
      setMessages((prev) => [...prev, userMessage, assistantMessage]);

      const body: ChatMessageRequest = {
        user_id: USER_ID,
        chat_session_id: chatSessionIdRef.current,
        message: trimmed,
        location: location ?? null,
      };

      let sawDone = false;
      try {
        const response = await fetch(chatMessageUrl(), {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Accept: "text/event-stream",
          },
          body: JSON.stringify(body),
        });

        if (!response.ok || !response.body) {
          throw new Error(
            `AI Service responded with ${response.status} ${response.statusText}`,
          );
        }

        for await (const event of parseSSEStream<ServerEvent>(response.body)) {
          onEvent?.(event);

          switch (event.type) {
            case "agent_step": {
              applyActivity(event);
              break;
            }
            case "session_created": {
              chatSessionIdRef.current = event.chat_session_id;
              setChatSessionId(event.chat_session_id);
              break;
            }
            case "token": {
              appendToAssistant(assistantId, event.content);
              break;
            }
            case "done": {
              // Stream for this turn is complete.
              sawDone = true;
              break;
            }
            default:
              // Non-transcript events are handled by the session stream or
              // the caller's onEvent callback.
              break;
          }
        }
        if (!sawDone) throw new Error("RidePilot's response was interrupted.");
      } catch (err) {
        const messageText =
          err instanceof Error ? err.message : "Failed to reach the AI Service.";
        setError(messageText);
        // Surface the failure inline so the user is not left with an empty
        // assistant bubble.
        setMessages((prev) =>
          prev.map((m) =>
            m.id === assistantId
              ? {
                  ...m,
                  activity: m.activity?.map((step) =>
                    step.status === "in_progress" || step.status === "retrying"
                      ? { ...step, status: "uncertain" as const, detail: "Connection interrupted" }
                      : step,
                  ),
                  content:
                    m.content.length > 0 || (m.activity?.length ?? 0) > 0
                      ? m.content
                      : `⚠️ ${messageText}`,
                  streaming: false,
                }
              : m,
          ),
        );
      } finally {
        finalizeAssistant(assistantId);
        setIsStreaming(false);
      }
    },
    [appendToAssistant, applyActivity, finalizeAssistant, isStreaming, onEvent],
  );

  return {
    messages,
    isStreaming,
    chatSessionId,
    userId: USER_ID,
    error,
    sendMessage,
    appendAssistantMessage,
    applyActivity,
  };
}
