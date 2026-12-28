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
  messages, approvalCard, approvalTurnId, choices = [],
}: {
  messages: ChatMessage[];
  approvalCard?: ReactNode;
  approvalTurnId?: string;
  choices?: Array<{ messageId: string | null; content: ReactNode }>;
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
          {choices.filter(choice => choice.messageId === message.id).map(choice => choice.content)}
        </div>
      ))}
      {choices.filter(choice => !messages.some(message => message.id === choice.messageId)).map(choice => choice.content)}
      {approvalCard && (!approvalTurnId || !messages.some((message) => message.turnId === approvalTurnId)) ? approvalCard : null}
      <div ref={bottomRef} />
    </div>
  );
}
