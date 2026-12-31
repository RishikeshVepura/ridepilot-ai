import type { LocationCandidate, PointRole, TripLocations } from "@/lib/types";

type CandidateGroup = {
  role: PointRole;
  messageId: string | null;
  candidates: LocationCandidate[];
  replacementSearchId?: string;
};

export function locationCandidateGroups(draft: TripLocations | null): CandidateGroup[] {
  if (!draft) return [];
  const groups = (["pickup", "dropoff"] as const).flatMap<CandidateGroup>(role => {
    const point = draft[role];
    if (point.status !== "AWAITING_SELECTION" || !point.candidates.length) return [];
    return [{ role, messageId: point.last_presented_message_id, candidates: point.candidates }];
  });
  const replacement = draft.replacement_options;
  if (replacement?.candidates.length) groups.push({
    role: replacement.role,
    messageId: replacement.message_id,
    candidates: replacement.candidates,
    replacementSearchId: replacement.search_id,
  });
  return groups;
}
