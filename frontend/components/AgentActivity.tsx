"use client";

import { useState } from "react";
import type { AgentStep, AgentStepStatus } from "@/lib/types";

function statusText(status: AgentStepStatus): string {
  switch (status) {
    case "in_progress": return "In progress";
    case "retrying": return "Retrying";
    case "completed": return "Completed";
    case "failed": return "Failed";
    case "uncertain": return "Outcome uncertain";
    case "skipped": return "Skipped";
    case "waiting_for_input": return "Waiting for your answer";
    case "waiting_for_approval": return "Waiting for your approval";
    case "declined": return "Declined";
  }
}

export function AgentActivity({ steps }: { steps: AgentStep[] }) {
  const [expanded, setExpanded] = useState(true);
  const visible = steps.filter((step) => step.kind !== "decision" || step.status !== "completed");
  if (visible.length === 0) return null;
  const busy = visible.some((step) => step.status === "in_progress" || step.status === "retrying");
  return (
    <section className="agent-activity" aria-label="RidePilot activity">
      <button
        type="button"
        className="agent-activity__toggle"
        aria-expanded={expanded}
        onClick={() => setExpanded((value) => !value)}
      >
        <span className="agent-activity__chevron" aria-hidden="true">{expanded ? "⌄" : "›"}</span>
        <span>RidePilot activity</span>
        <span className="agent-activity__count">{visible.length} {visible.length === 1 ? "step" : "steps"}</span>
      </button>
      {expanded && (
        <div className="agent-activity__rows" aria-live={busy ? "polite" : "off"}>
          {visible.map((step) => (
            <div className="agent-step" key={step.step_id}>
              <div className="agent-step__main">
                <span className={`agent-step__icon agent-step__icon--${step.status}`} aria-hidden="true">
                  {step.status === "in_progress" || step.status === "retrying" ? <span className="agent-step__spinner" />
                    : step.status === "completed" ? "✓"
                    : step.status === "failed" ? "×"
                    : step.status === "uncertain" ? "!"
                    : step.status === "skipped" || step.status === "declined" ? "−"
                    : "◷"}
                </span>
                <span className="agent-step__label">{step.label}</span>
                <span className="agent-step__status">
                  {step.status === "retrying" && step.attempt && step.max_attempts
                    ? `Retrying ${step.attempt} of ${step.max_attempts}`
                    : statusText(step.status)}
                </span>
              </div>
              {step.failedAttempts.map((attempt) => (
                <div className="agent-step__attempt" key={attempt.number}>
                  <span aria-hidden="true">×</span> Attempt {attempt.number} failed{attempt.detail ? ` · ${attempt.detail}` : ""}
                </div>
              ))}
              {step.detail && <div className="agent-step__detail">{step.detail}</div>}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
