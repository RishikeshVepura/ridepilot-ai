"use client";

import type { LocationCandidate, PointRole } from "@/lib/types";

export function LocationCandidateCards({ role, candidates, focused, busy, onFocus, onChoose }: {
  role: PointRole;
  candidates: LocationCandidate[];
  focused: string | null;
  busy: boolean;
  onFocus: (candidate: LocationCandidate) => void;
  onChoose: (candidate: LocationCandidate) => void;
}) {
  return (
    <section className="location-choices" aria-label={role === "pickup" ? "Pickup choices" : "Drop-off choices"}>
      <h3>{role === "pickup" ? "Pickup choices" : "Drop-off choices"}</h3>
      <ol className="location-choices__list">
        {candidates.map(candidate => (
          <li value={candidate.ordinal} key={candidate.candidate_id}
            className={focused === candidate.candidate_id ? "location-choice location-choice--focused" : "location-choice"}>
            <span>{candidate.label}</span>
            <div className="location-controls">
              <button type="button" onClick={() => onFocus(candidate)} aria-pressed={focused === candidate.candidate_id}
                aria-label={`Show ${candidate.label} on map`}>Show on map</button>
              <button type="button" className="location-primary" onClick={() => onChoose(candidate)} disabled={busy}
                aria-label={`Choose ${candidate.label}`}>Choose</button>
            </div>
          </li>
        ))}
      </ol>
    </section>
  );
}
