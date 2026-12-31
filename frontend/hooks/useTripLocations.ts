"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { tripLocationsUrl } from "@/lib/config";
import { readTurn } from "@/lib/sse";
import type { LocationAction, LocationActionResult, ServerEvent, TripLocations } from "@/lib/types";

export function useTripLocations(
  session: string | null,
  user: string,
  ensureSession: () => Promise<string>,
  onEvent: (event: ServerEvent) => void,
  restoreMessages: (session?: string | null, expectedMessage?: string | null) => Promise<boolean>,
) {
  const [draft, setDraft] = useState<TripLocations | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [failed, setFailed] = useState<LocationActionResult["action"] | null>(null);
  const latest = useRef<TripLocations | null>(null);
  const activeSession = useRef(session);
  const saving = useRef(false);
  const queuedMove = useRef<LocationAction | null>(null);
  const eventHandler = useRef(onEvent);
  eventHandler.current = onEvent;
  activeSession.current = session;

  const applySnapshot = useCallback((value: TripLocations) => {
    if (activeSession.current && activeSession.current !== value.chat_session_id) return;
    const current = latest.current;
    if (current?.chat_session_id === value.chat_session_id && (
      current.version > value.version ||
      (current.version === value.version && current.updated_at > value.updated_at)
    )) return;
    latest.current = value;
    setDraft(value);
  }, []);

  const refresh = useCallback(async (id = activeSession.current) => {
    if (!id) return null;
    const res = await fetch(`${tripLocationsUrl(id)}?user_id=${encodeURIComponent(user)}`, { cache: "no-store" });
    if (!res.ok) throw new Error("Could not load pickup and drop-off.");
    const value: TripLocations = await res.json();
    applySnapshot(value);
    return latest.current?.chat_session_id === id ? latest.current : null;
  }, [applySnapshot, user]);

  const storageKey = useCallback((id: string) => `ridepilot_location_action:${user}:${id}`, [user]);
  const actionIds = useCallback((id: string): string[] => {
    try { return JSON.parse(window.localStorage.getItem(storageKey(id)) ?? "[]"); }
    catch { return []; }
  }, [storageKey]);
  const trackAction = (id: string, actionId: string) => {
    window.localStorage.setItem(storageKey(id), JSON.stringify([...new Set([...actionIds(id), actionId])]));
  };
  const forgetAction = useCallback((id: string, actionId: string) => {
    const pending = actionIds(id).filter(saved => saved !== actionId);
    if (pending.length) window.localStorage.setItem(storageKey(id), JSON.stringify(pending));
    else window.localStorage.removeItem(storageKey(id));
  }, [actionIds, storageKey]);

  const recover = useCallback(async (id = activeSession.current) => {
    if (!id) return;
    for (const actionId of actionIds(id)) {
      const res = await fetch(`${tripLocationsUrl(id)}/actions/${encodeURIComponent(actionId)}?user_id=${encodeURIComponent(user)}`,
        { cache: "no-store" });
      if (!actionIds(id).includes(actionId)) continue;
      if (res.status === 404) {
        forgetAction(id, actionId);
        continue;
      }
      if (!res.ok) continue;
      const result: LocationActionResult = await res.json();
      if (!actionIds(id).includes(actionId) || activeSession.current !== id) continue;
      applySnapshot(result.trip_locations);
      const action = result.action;
      if (action.continuation_status === "PENDING" || action.continuation_status === "RUNNING") {
        setNotice("Your location was saved. Waiting for the assistant’s reply.");
        continue;
      }
      if (action.continuation_status === "COMPLETED" && action.continuation_message_id) {
        if (!await restoreMessages(id, action.continuation_message_id)) continue;
        if (!actionIds(id).includes(actionId) || activeSession.current !== id) continue;
      }
      const canRetry = action.continuation_status === "FAILED" && action.continuation_retry_safe
        && action.result_version === latest.current?.version;
      if (!canRetry) forgetAction(id, actionId);
      else setFailed(action);
      setNotice(action.continuation_status === "FAILED"
        ? "Your location was saved, but the assistant couldn’t finish replying." : null);
    }
  }, [actionIds, applySnapshot, forgetAction, restoreMessages, user]);

  useEffect(() => {
    if (!session) {
      latest.current = null;
      setDraft(null);
      return;
    }
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    void refresh(session).catch(e => { if (!stopped) setNotice(e.message); });
    const check = async () => {
      if (!saving.current) await recover(session).catch(() => undefined);
      if (!stopped) timer = setTimeout(check, 2000);
    };
    void check();
    return () => { stopped = true; clearTimeout(timer); };
  }, [recover, refresh, session]);

  const submit = async (action: LocationAction) => {
    if (saving.current) {
      if (action.type === "move_pin") queuedMove.current = action;
      return;
    }
    saving.current = true;
    setBusy(true);
    setNotice(null);
    setFailed(null);
    let id: string | undefined;
    try {
      id = await ensureSession();
      let next: LocationAction | null = action;
      let displayed = draft?.chat_session_id === id ? draft : null;
      while (next) {
        const value = displayed ?? await refresh(id);
        if (!value) throw new Error("Open your latest pickup and drop-off and try again.");
        const actionId = crypto.randomUUID();
        trackAction(id, actionId);
        const response = await fetch(`${tripLocationsUrl(id)}/actions`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ user_id: user, action_id: actionId, expected_version: value.version, action: next }),
        });
        if (response.status === 409) {
          const conflict = await response.json();
          if (conflict.detail?.draft) applySnapshot(conflict.detail.draft);
          forgetAction(id, actionId);
          queuedMove.current = null;
          setNotice("Your locations changed. Review the latest points before trying again.");
          break;
        }
        if (!response.ok) {
          if (response.status < 500) forgetAction(id, actionId);
          throw new Error("Could not save that location. Check your points and try again.");
        }
        if (response.headers.get("content-type")?.includes("text/event-stream")) {
          await readTurn(response, eventHandler.current);
          await recover(id);
          await refresh(id);
        } else {
          const saved: LocationActionResult = await response.json();
          applySnapshot(saved.trip_locations);
          if (!saved.action.continuation_status) forgetAction(id, actionId);
          else await recover(id);
        }
        displayed = latest.current;
        next = queuedMove.current;
        queuedMove.current = null;
      }
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Could not save that location.");
      if (id) {
        await refresh(id).catch(() => undefined);
        await recover(id).catch(() => undefined);
      }
    } finally {
      queuedMove.current = null;
      saving.current = false;
      setBusy(false);
    }
  };

  const resume = async () => {
    if (!session || !failed || saving.current || failed.result_version !== latest.current?.version) return;
    saving.current = true;
    setBusy(true);
    trackAction(session, failed.action_id);
    try {
      const response = await fetch(`${tripLocationsUrl(session)}/actions/${failed.action_id}/resume`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_id: user }),
      });
      if (response.status === 409) await refresh(session);
      else await readTurn(response, eventHandler.current);
      await recover(session);
    } catch {
      setNotice("Could not reconnect to the reply. Checking the saved action.");
      await recover(session).catch(() => undefined);
    } finally {
      saving.current = false;
      setBusy(false);
    }
  };

  return { draft, busy, notice, failed, submit, resume, refresh, recover, applySnapshot };
}
