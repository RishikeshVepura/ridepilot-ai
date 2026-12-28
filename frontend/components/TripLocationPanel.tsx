"use client";

import dynamic from "next/dynamic";
import { useState } from "react";
import type { LocationAction, LocationCandidate, PointRole, TripLocations } from "@/lib/types";

const Map = dynamic(() => import("./TripLocationMap"), {
  ssr: false,
  loading: () => <div className="trip-location-map">Loading map…</div>,
});
const roles = ["pickup", "dropoff"] as const;
const labels = { pickup: "Pickup", dropoff: "Drop-off" };

export function TripLocationPanel({ draft, focused, busy, chatBusy, notice, onAction, onFocus, onRetry }: {
  draft: TripLocations | null;
  focused: LocationCandidate | null;
  busy: boolean;
  chatBusy: boolean;
  notice: string | null;
  onAction: (action: LocationAction) => Promise<void>;
  onFocus: (candidate: LocationCandidate) => void;
  onRetry?: () => void;
}) {
  const [placing, setPlacing] = useState<PointRole | null>(null);
  const [locating, setLocating] = useState(false);
  const [gpsMessage, setGpsMessage] = useState<string | null>(null);

  function locate() {
    if (!navigator.geolocation) {
      setGpsMessage("Location isn’t available here. Type an address or place a pickup pin.");
      return;
    }
    setLocating(true);
    setGpsMessage(null);
    navigator.geolocation.getCurrentPosition(
      async ({ coords, timestamp }) => {
        try {
          await onAction({ type: "submit_gps", role: "pickup", lat: coords.latitude,
            lng: coords.longitude, accuracy_m: coords.accuracy, captured_at: new Date(timestamp).toISOString() });
        } finally { setLocating(false); }
      },
      async error => {
        const reason = error.code === 1 ? "PERMISSION_DENIED" : error.code === 3 ? "TIMEOUT" : "POSITION_UNAVAILABLE";
        setGpsMessage(error.code === 1
          ? "Location access was denied. Check browser permissions, type an address, or place a pin."
          : "Couldn’t get your location. Try again, type an address, or place a pin.");
        try { await onAction({ type: "gps_failed", role: "pickup", reason }); }
        finally { setLocating(false); }
      },
      { enableHighAccuracy: true, maximumAge: 0, timeout: 15000 },
    );
  }

  return (
    <section className="trip-location-panel" aria-label="Pickup and drop-off">
      <div className="trip-location-points">
        {roles.map(role => {
          const point = draft?.[role];
          const description = point?.status === "SELECTED" ? point.label
            : point?.status === "SEARCHING" ? "Searching…"
            : point?.status === "NEEDS_REFRESH" ? "Nearby choices need a refresh"
            : point?.status === "AWAITING_SELECTION" ? "Choose an option in chat"
            : "Enter a location in chat or place a pin";
          return (
            <div className="trip-location-point" key={role}>
              <strong>{labels[role]}</strong>
              <span>{description}</span>
              {role === "pickup" && point?.gps_accuracy_m != null && (
                <small>GPS accuracy ±{Math.round(point.gps_accuracy_m)} m</small>
              )}
              <div className="location-controls">
                <button type="button" disabled={busy || locating} aria-pressed={placing === role}
                  onClick={() => setPlacing(current => current === role ? null : role)}>
                  {placing === role ? "Cancel placement" : point?.status === "SELECTED" ? `Move ${labels[role].toLowerCase()} pin` : `Place ${labels[role].toLowerCase()} pin`}
                </button>
                {role === "pickup" && <button type="button" onClick={locate}
                  disabled={busy || locating}>{locating ? "Getting location…" : "Use current location"}</button>}
              </div>
            </div>
          );
        })}
      </div>
      {placing && <p role="status">Click the map to place the {labels[placing].toLowerCase()}, or pan and use the map center.</p>}
      <Map draft={draft} focused={focused} placing={placing} busy={busy || locating}
        onAction={onAction} onFocus={onFocus} onPlaced={() => setPlacing(null)} />
      <div aria-live="polite" className="trip-location-feedback">
        {gpsMessage && <p>{gpsMessage}</p>}
        {notice && <p>{notice}</p>}
        {busy && <p>Saving locations…</p>}
        {onRetry && <button type="button" disabled={busy || chatBusy} onClick={onRetry}>Retry assistant reply</button>}
        {draft?.status === "CONFIRMED" && <p>Pickup and drop-off confirmed</p>}
      </div>
      {draft?.status !== "CONFIRMED" && draft?.pickup.status === "SELECTED" &&
        draft.dropoff.status === "SELECTED" && (
          <button type="button" className="location-primary trip-location-confirm" disabled={busy || locating || chatBusy || placing !== null}
            onClick={() => void onAction({ type: "confirm_pickup_dropoff" })}>Confirm pickup and drop-off</button>
        )}
    </section>
  );
}
