"use client";

import type { LocationCandidate, PointRole } from "@/lib/types";

export function LocationCandidateCards({ role, candidates, focused, busy, replacement, onFocus, onChoose }: {
  role: PointRole;
  candidates: LocationCandidate[];
  focused: string | null;
  busy: boolean;
  replacement?: boolean;
  onFocus: (candidate: LocationCandidate) => void;
  onChoose: (candidate: LocationCandidate) => void;
}) {
  const point = role === "pickup" ? "pickup" : "drop-off";
  const heading = replacement ? `Replacement ${point} choices`
    : role === "pickup" ? "Pickup choices" : "Drop-off choices";
  const chooseLabel = replacement ? `Choose as ${point}` : "Choose";
  return (
    <section className="location-choices" aria-label={heading}>
      <h3>{heading}</h3>
      <ol className="location-choices__list">
        {candidates.map(candidate => (
          <li value={candidate.ordinal} key={candidate.candidate_id}
            className={focused === candidate.candidate_id ? "location-choice location-choice--focused" : "location-choice"}>
            <span>{candidate.label}</span>
            <div className="location-controls">
              <button type="button" onClick={() => onFocus(candidate)} aria-pressed={focused === candidate.candidate_id}
                aria-label={`Show ${candidate.label} on map`}>Show on map</button>
              <button type="button" className="location-primary" onClick={() => onChoose(candidate)} disabled={busy}
                aria-label={replacement ? `${chooseLabel}: ${candidate.label}` : `Choose ${candidate.label}`}>
                {chooseLabel}
              </button>
            </div>
          </li>
        ))}
      </ol>
    </section>
  );
}
