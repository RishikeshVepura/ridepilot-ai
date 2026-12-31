"use client";

import { useEffect, useRef, useState } from "react";
import L from "leaflet";
import { MapContainer, Marker, Polyline, Popup, TileLayer, useMapEvents } from "react-leaflet";
import "leaflet/dist/leaflet.css";
import { locationCandidateGroups } from "@/lib/locationCandidates";
import type { LocationAction, LocationCandidate, PointRole, TripLocations } from "@/lib/types";

const roles = ["pickup", "dropoff"] as const;
const world: [number, number] = [20, 0];

function icon(text: string, role: PointRole, selected: boolean, focused = false, replacement = false) {
  const badge = document.createElement("span");
  badge.className = "location-map-pin__badge";
  const label = document.createElement("span");
  label.className = "location-map-pin__label";
  label.textContent = text;
  badge.append(label);
  return L.divIcon({
    html: badge,
    className: `location-map-pin location-map-pin--${role}${selected ? " location-map-pin--selected" : ""}${focused ? " location-map-pin--focused" : ""}${replacement ? " location-map-pin--replacement" : ""}`,
    // The badge's tip sits at the horizontal center, 2 px above the bottom.
    iconSize: [30, 30], iconAnchor: [15, 28], popupAnchor: [0, -24],
  });
}

type Position = [number, number];

function MapControls({ positions, fitKey, replacementSearchId, focused, placing, busy, onPlace }: {
  positions: Position[];
  fitKey: string;
  replacementSearchId?: string;
  focused: LocationCandidate | null;
  placing: PointRole | null;
  busy: boolean;
  onPlace: (lat: number, lng: number) => void;
}) {
  const map = useMapEvents({
    click: event => { if (placing && !busy) onPlace(event.latlng.lat, event.latlng.wrap().lng); },
  });
  const fit = useRef("");
  const preview = useRef<string>();
  const moved = useRef(false);
  const controls = useRef<HTMLDivElement>(null);
  const [hasViewport, setHasViewport] = useState(false);
  useEffect(() => {
    if (controls.current) L.DomEvent.disableClickPropagation(controls.current);
  }, []);
  useMapEvents({ dragstart: () => { moved.current = true; } });
  useEffect(() => {
    const container = map.getContainer();
    const observer = new ResizeObserver(() => {
      const visible = container.clientWidth > 0 && container.clientHeight > 0;
      if (visible) map.invalidateSize({ pan: false });
      setHasViewport(visible);
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, [map]);
  useEffect(() => {
    if (!hasViewport || !positions.length || fit.current === fitKey) return;
    const newPreview = replacementSearchId && preview.current !== replacementSearchId;
    if (!fit.current || !moved.current || newPreview) {
      map.fitBounds(positions, { padding: [35, 35], maxZoom: 15 });
    }
    preview.current = replacementSearchId;
    fit.current = fitKey;
  }, [fitKey, hasViewport, map, positions, replacementSearchId]);
  useEffect(() => {
    if (hasViewport && focused) map.setView([focused.lat, focused.lng], Math.max(14, map.getZoom()));
  }, [focused, hasViewport, map]);
  return <div ref={controls} className="location-map-tools">
    {positions.length > 0 && <button type="button" onClick={() => {
      map.invalidateSize({ pan: false });
      map.fitBounds(positions, { padding: [35, 35], maxZoom: 15, animate: false });
    }}>Fit all pins</button>}
    {placing && <button type="button" disabled={busy} onClick={() => {
      const center = map.getCenter().wrap();
      onPlace(center.lat, center.lng);
    }}>Use map center</button>}
  </div>;
}

export default function TripLocationMap({ draft, focused, placing, busy, onAction, onFocus, onPlaced }: {
  draft: TripLocations | null;
  focused: LocationCandidate | null;
  placing: PointRole | null;
  busy: boolean;
  onAction: (action: LocationAction) => Promise<void>;
  onFocus: (candidate: LocationCandidate) => void;
  onPlaced: () => void;
}) {
  const map = useRef<L.Map>(null);
  const [pendingPositions, setPendingPositions] = useState<Partial<Record<PointRole, Position>>>({});
  useEffect(() => { if (!busy) setPendingPositions({}); }, [busy]);
  const confirmed =
    draft?.confirmed_version != null && !pendingPositions.pickup && !pendingPositions.dropoff
      ? draft.confirmed_pickup_dropoff
      : null;
  const candidates = locationCandidateGroups(draft).flatMap(({ role, candidates, replacementSearchId }) =>
    candidates.map(candidate => ({ role, candidate, replacement: !!replacementSearchId })));
  const points = roles.flatMap(role => {
    const point = draft?.[role];
    if (point?.status !== "SELECTED" || point.lat === null || point.lng === null) return [];
    const savedPosition: Position = [point.lat, point.lng];
    return [{ role, label: point.label ?? role, savedPosition, position: pendingPositions[role] ?? savedPosition }];
  });
  const positions = [...points.map(p => p.position), ...candidates.map(({ candidate }) =>
    [candidate.lat, candidate.lng] as Position)];
  const fitKey = [
    ...points.map(point => `${point.role}:${point.savedPosition.join(",")}`),
    ...candidates.map(({ candidate }) => candidate.candidate_id),
  ].join(":");
  return (
    <MapContainer ref={map} center={positions[0] ?? world} zoom={positions.length ? 13 : 2}
      className="trip-location-map" scrollWheelZoom={false} aria-label="Pickup and drop-off map">
      <TileLayer url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
        attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors' />
      {confirmed && <Polyline
        positions={[[confirmed.pickup.lat, confirmed.pickup.lng], [confirmed.dropoff.lat, confirmed.dropoff.lng]]}
        className="trip-location-map__line"
        pathOptions={{ color: "#5b8cff", weight: 3, dashArray: "6 8" }}
        interactive={false}
      />}
      <MapControls positions={positions} fitKey={fitKey} replacementSearchId={draft?.replacement_options?.search_id}
        focused={focused} placing={placing} busy={busy}
        onPlace={(lat, lng) => {
          if (!placing) return;
          setPendingPositions(prev => ({ ...prev, [placing]: [lat, lng] }));
          void onAction({ type: "place_pin", role: placing, lat, lng });
          onPlaced();
        }} />
      {points.map(point => <Marker key={point.role} position={point.position} draggable={!placing}
        title={point.role === "pickup" ? "Pickup pin" : "Drop-off pin"}
        icon={icon(point.role === "pickup" ? "P" : "D", point.role, true)}
        eventHandlers={{
          dragstart: () => map.current?.getContainer().classList.add("trip-location-map--dragging-pin"),
          dragend: event => {
            const pos = (event.target as L.Marker).getLatLng().wrap();
            setPendingPositions(prev => ({ ...prev, [point.role]: [pos.lat, pos.lng] }));
            map.current?.getContainer().classList.remove("trip-location-map--dragging-pin");
            void onAction({ type: "move_pin", role: point.role, lat: pos.lat, lng: pos.lng });
          },
        }}><Popup>{point.label}</Popup></Marker>)}
      {candidates.map(({ candidate, role, replacement }) => <Marker key={candidate.candidate_id}
        position={[candidate.lat, candidate.lng]}
        title={replacement ? `Proposed ${role === "pickup" ? "pickup" : "drop-off"}: ${candidate.label}` : candidate.label}
        icon={icon(String(candidate.ordinal), role, false, focused?.candidate_id === candidate.candidate_id, replacement)}
        eventHandlers={{ click: () => onFocus(candidate) }}><Popup>{candidate.label}</Popup></Marker>)}
    </MapContainer>
  );
}
