"use client";

import { useEffect, useRef, type ReactNode } from "react";

import type { ChatMessage } from "@/lib/types";
import { MessageBubble } from "./MessageBubble";
import { AgentActivity } from "./AgentActivity";

/**
 * The scrollable transcript. Auto-scrolls to the newest content as messages
 * arrive or stream in, and shows an empty-state prompt before the first message.
 */
export function MessageList({
  messages, approvalCard, approvalTurnId,
}: {
  messages: ChatMessage[];
  approvalCard?: ReactNode;
  approvalTurnId?: string;
}) {
  const bottomRef = useRef<HTMLDivElement>(null);

  // Keep the latest tokens in view as the assistant streams.
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, approvalCard]);

  if (messages.length === 0) {
    return (
      <div className="message-list message-list--empty">
        <div className="empty-state">
          <h2>Where would you like to go?</h2>
          <p>
            Ask for a ride in plain language, e.g.{" "}
            <em>&ldquo;Find me a ride to the airport&rdquo;</em>.
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="message-list">
      {messages.map((message) => (
        <div key={message.id} className="message-turn">
          {message.activity && <AgentActivity steps={message.activity} />}
          {approvalCard && approvalTurnId === message.turnId && approvalTurnId ? approvalCard : null}
          {(message.content.trim() || (message.streaming && !message.activity?.length)) && <MessageBubble message={message} />}
        </div>
      ))}
      {approvalCard && (!approvalTurnId || !messages.some((message) => message.turnId === approvalTurnId)) ? approvalCard : null}
      <div ref={bottomRef} />
    </div>
  );
}
