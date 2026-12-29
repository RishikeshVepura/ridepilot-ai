"use client";

import { useEffect, useRef, useState } from "react";
import L from "leaflet";
import { MapContainer, Marker, Popup, TileLayer, useMap, useMapEvents } from "react-leaflet";
import "leaflet/dist/leaflet.css";
import type { LocationAction, LocationCandidate, PointRole, TripLocations } from "@/lib/types";

const roles = ["pickup", "dropoff"] as const;
const world: [number, number] = [20, 0];

function icon(text: string, role: PointRole, selected: boolean, focused = false) {
  const badge = document.createElement("span");
  badge.className = "location-map-pin__badge";
  const label = document.createElement("span");
  label.className = "location-map-pin__label";
  label.textContent = text;
  badge.append(label);
  return L.divIcon({
    html: badge,
    className: `location-map-pin location-map-pin--${role}${selected ? " location-map-pin--selected" : ""}${focused ? " location-map-pin--focused" : ""}`,
    // The badge's tip sits at the horizontal center, 2 px above the bottom.
    iconSize: [30, 30], iconAnchor: [15, 28], popupAnchor: [0, -24],
  });
}

type Position = [number, number];

function MapControls({ positions, fitKey, focused, placing, busy, onPlace }: {
  positions: Position[];
  fitKey: string;
  focused: LocationCandidate | null;
  placing: PointRole | null;
  busy: boolean;
  onPlace: (lat: number, lng: number) => void;
}) {
  const map = useMapEvents({
    click: event => { if (placing && !busy) onPlace(event.latlng.lat, event.latlng.wrap().lng); },
  });
  const fit = useRef("");
  const moved = useRef(false);
  const controls = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (controls.current) L.DomEvent.disableClickPropagation(controls.current);
  }, []);
  useMapEvents({ dragstart: () => { moved.current = true; } });
  useEffect(() => {
    const observer = new ResizeObserver(() => map.invalidateSize({ pan: false }));
    observer.observe(map.getContainer());
    return () => observer.disconnect();
  }, [map]);
  useEffect(() => {
    if (!positions.length || fit.current === fitKey) return;
    if (!fit.current || !moved.current) map.fitBounds(positions, { padding: [35, 35], maxZoom: 15 });
    fit.current = fitKey;
  }, [fitKey, map, positions]);
  useEffect(() => {
    if (focused) map.setView([focused.lat, focused.lng], Math.max(14, map.getZoom()));
  }, [focused, map]);
  return <div ref={controls} className="location-map-tools">
    {positions.length > 0 && <button type="button" onClick={() =>
      map.fitBounds(positions, { padding: [35, 35], maxZoom: 15 })}>Fit all pins</button>}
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
  const [dragged, setDragged] = useState<Partial<Record<PointRole, Position>>>({});
  useEffect(() => { if (!busy) setDragged({}); }, [busy]);
  const candidates = roles.flatMap(role => draft?.[role].status === "AWAITING_SELECTION"
    ? draft[role].candidates.map(candidate => ({ role, candidate })) : []);
  const points = roles.flatMap(role => {
    const point = draft?.[role];
    if (point?.status !== "SELECTED" || point.lat === null || point.lng === null) return [];
    return [{ role, label: point.label ?? role, position: dragged[role] ?? [point.lat, point.lng] as Position }];
  });
  const positions = [...points.map(p => p.position), ...candidates.map(({ candidate }) =>
    [candidate.lat, candidate.lng] as Position)];
  const fitKey = [...points.map(p => p.role), ...candidates.map(c => c.candidate.candidate_id)].join(":");
  return (
    <MapContainer center={positions[0] ?? world} zoom={positions.length ? 13 : 2}
      className="trip-location-map" scrollWheelZoom={false} aria-label="Pickup and drop-off map">
      <TileLayer url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
        attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors' />
      <MapControls positions={positions} fitKey={fitKey} focused={focused} placing={placing} busy={busy}
        onPlace={(lat, lng) => {
          if (!placing) return;
          void onAction({ type: "place_pin", role: placing, lat, lng });
          onPlaced();
        }} />
      {points.map(point => <Marker key={point.role} position={point.position} draggable={!placing}
        title={point.role === "pickup" ? "Pickup pin" : "Drop-off pin"}
        icon={icon(point.role === "pickup" ? "P" : "D", point.role, true)}
        eventHandlers={{ dragend: event => {
          const pos = (event.target as L.Marker).getLatLng().wrap();
          setDragged(prev => ({ ...prev, [point.role]: [pos.lat, pos.lng] }));
          void onAction({ type: "move_pin", role: point.role, lat: pos.lat, lng: pos.lng });
        } }}><Popup>{point.label}</Popup></Marker>)}
      {candidates.map(({ candidate, role }) => <Marker key={candidate.candidate_id}
        position={[candidate.lat, candidate.lng]} title={candidate.label}
        icon={icon(String(candidate.ordinal), role, false, focused?.candidate_id === candidate.candidate_id)}
        eventHandlers={{ click: () => onFocus(candidate) }}><Popup>{candidate.label}</Popup></Marker>)}
    </MapContainer>
  );
}
