import type { ApprovalRequestEvent } from "@/lib/types";

interface BookingApprovalCardProps {
  approval: ApprovalRequestEvent;
  busy: boolean;
  disabled: boolean;
  error: string | null;
  onDecision: (decision: "APPROVED" | "DENIED") => void;
}

/** Show the exact offer and the decision that authorizes provider booking. */
export function BookingApprovalCard({
  approval,
  busy,
  disabled,
  error,
  onDecision,
}: BookingApprovalCardProps) {
  const alreadyApproved = approval.status === "APPROVED";
  const price = new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: approval.currency,
  }).format(approval.final_price);
  const expiresAt = new Date(approval.expires_at).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });

  return (
    <section className="approval-card" aria-labelledby="approval-card-title">
      <div className="approval-card__heading">
        <span className="approval-card__icon" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
            <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z" />
            <path d="m9 12 2 2 4-4" />
          </svg>
        </span>
        <div>
          <p className="approval-card__eyebrow">
            {alreadyApproved ? "Approval recorded" : "Your approval is required"}
          </p>
          <h2 id="approval-card-title">
            {alreadyApproved ? "Finish your booking" : "Ready to book this ride?"}
          </h2>
        </div>
      </div>

      <div className="approval-card__offer">
        <div className="approval-card__ride">
          <span className="approval-card__label">Selected ride</span>
          <strong>
            {approval.provider} <span aria-hidden="true">·</span> {approval.ride_type}
          </strong>
        </div>
        <div className="approval-card__price">
          <span className="approval-card__label">Maximum approved price</span>
          <strong>{price}</strong>
        </div>
      </div>

      <p className="approval-card__explanation">
        {alreadyApproved
          ? "You approved this ride. Retry to complete or check the booking."
          : `Approve to place this booking for no more than ${price}. If the price rises, the booking will not go through.`}
      </p>
      <p className="approval-card__expiry">Offer expires {expiresAt}</p>

      <div className="approval-card__actions">
        <button
          type="button"
          className="approval-card__confirm"
          disabled={disabled || busy}
          onClick={() => onDecision("APPROVED")}
        >
          {busy
            ? "Processing…"
            : alreadyApproved
              ? "Retry confirmation"
              : "Approve and book ride"}
        </button>
        {!alreadyApproved && (
          <button
            type="button"
            className="approval-card__decline"
            disabled={disabled || busy}
            onClick={() => onDecision("DENIED")}
          >
            Decline
          </button>
        )}
      </div>
      {error && <p className="approval-card__error" role="alert">{error}</p>}
    </section>
  );
}
