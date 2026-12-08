"""Human approval lifecycle; never infer approval from chat text."""

import asyncio
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from integrations.http_client import ToolError, booking_client
from models.approval_models import ApprovalRequest
from models.chat_models import ChatMessage, MessageRole
from repositories.approval_repository import ApprovalRepository


class ApprovalError(Exception):
    """A human approval is missing, invalid, expired, or already decided."""


class ApprovalExecutionError(Exception):
    """The approved action did not reach a known final outcome; retry is safe."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _offer(booking: dict) -> tuple[uuid.UUID, uuid.UUID, Decimal]:
    if booking.get("status") != "FINAL_PRICE_VERIFIED":
        raise ApprovalError("Booking requires a current verified price")
    try:
        booking_id = uuid.UUID(str(booking["id"]))
        version = uuid.UUID(str(booking["verification_version"]))
        price = Decimal(str(booking["final_price"])).quantize(Decimal("0.01"))
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise ApprovalError("Verified booking details are incomplete") from exc
    if price <= 0:
        raise ApprovalError("Verified price must be positive")
    return booking_id, version, price


def _assert_scope(booking: dict, chat_session_id: uuid.UUID, user_id: str) -> None:
    if (
        booking.get("user_id") != user_id
        or str(booking.get("chat_session_id")) != str(chat_session_id)
    ):
        raise ApprovalError("Booking does not belong to this chat session")


class ApprovalService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = ApprovalRepository(db)

    async def create_pending(
        self, *, chat_session_id: uuid.UUID, user_id: str, booking: dict
    ) -> dict:
        _assert_scope(booking, chat_session_id, user_id)
        booking_id, version, price = _offer(booking)
        latest = await self.repo.latest_for_booking(
            chat_session_id, user_id, booking_id, lock=True
        )
        if latest is not None and latest.verification_version == version:
            if latest.status == "PENDING" and latest.expires_at > _now():
                # A disconnected POST stream may have lost the only token.
                # A fresh request replaces that card.
                latest.status = "EXPIRED"
            if latest.status == "APPROVED" and not latest.consumed:
                raise ApprovalError("The approved booking action is still in progress")
        token = secrets.token_urlsafe(32)
        request = ApprovalRequest(
            id=uuid.uuid4(),
            chat_session_id=chat_session_id,
            user_id=user_id,
            capability_hash=hashlib.sha256(token.encode()).hexdigest(),
            booking_id=booking_id,
            provider=str(booking["provider"]),
            ride_type=str(booking["ride_type"]),
            final_price=price,
            currency=str(booking["currency"]),
            verification_version=version,
            expires_at=_now() + timedelta(minutes=15),
        )
        self.db.add(request)
        await self.db.commit()
        return {
            "type": "approval_request",
            **self.public(request),
            "capability_token": token,
        }

    @staticmethod
    def public(request: ApprovalRequest) -> dict:
        return {
            "request_id": str(request.id),
            "booking_id": str(request.booking_id),
            "provider": request.provider,
            "ride_type": request.ride_type,
            "final_price": float(request.final_price),
            "currency": request.currency,
            "verification_version": str(request.verification_version),
            "expires_at": request.expires_at.isoformat(),
            "status": request.status,
        }

    async def get_with_token(
        self, request_id: uuid.UUID, token: str
    ) -> ApprovalRequest:
        request = await self.repo.get_locked(request_id)
        if request is None or not hmac.compare_digest(
            request.capability_hash, hashlib.sha256(token.encode()).hexdigest()
        ):
            raise ApprovalError("Approval request is unavailable")
        if request.status == "PENDING" and request.expires_at <= _now():
            request.status = "EXPIRED"
            await self.db.commit()
        return request

    async def decide(
        self, request_id: uuid.UUID, token: str, decision: str
    ) -> dict:
        if decision not in ("APPROVED", "DENIED"):
            raise ApprovalError("Decision must be APPROVED or DENIED")
        request = await self.get_with_token(request_id, token)
        if request.status not in ("PENDING", decision):
            raise ApprovalError(f"Approval request is already {request.status.lower()}")
        if decision == "DENIED":
            reply = "You declined the booking. Nothing was booked."
            if request.status == "PENDING":
                request.status = "DENIED"
                await self._save_outcome(request, reply)
            return {**self.public(request), "reply": reply}

        # Record the decision first. A failed upstream call leaves an approved,
        # unconsumed request that can be retried with the same booking ID.
        if request.status == "PENDING":
            request.status = "APPROVED"
            await self.db.commit()
        # Serialize retries after recording approval, so only one request
        # writes the final chat outcome even if the UI submits twice.
        await self.db.refresh(request, with_for_update=True)
        if request.consumed:
            return {
                **self.public(request),
                "reply": "Your booking is confirmed.",
                "booking": {
                    "id": str(request.booking_id),
                    "user_id": request.user_id,
                    "chat_session_id": str(request.chat_session_id),
                    "status": "CONFIRMED",
                },
            }

        try:
            booking = await booking_client.request(
                "get_booking", "GET", f"/bookings/{request.booking_id}"
            )
        except ToolError as exc:
            raise ApprovalExecutionError(
                "Could not check the booking. Please retry."
            ) from exc

        try:
            _assert_scope(booking, request.chat_session_id, request.user_id)
        except ApprovalError as exc:
            raise ApprovalExecutionError(
                "Booking ownership changed. Please contact support."
            ) from exc

        try:
            if booking.get("status") not in ("FINAL_PRICE_VERIFIED", "CONFIRMED"):
                raise ApprovalError("Booking is no longer confirmable")
            booking_id = uuid.UUID(str(booking["id"]))
            version = uuid.UUID(str(booking["verification_version"]))
            price = Decimal(str(booking["final_price"])).quantize(Decimal("0.01"))
            matches = (
                booking_id == request.booking_id
                and version == request.verification_version
                and (
                    price == request.final_price
                    if booking["status"] == "FINAL_PRICE_VERIFIED"
                    else 0 < price <= request.final_price
                )
                and booking.get("provider") == request.provider
                and booking.get("ride_type") == request.ride_type
                and booking.get("currency") == request.currency
            )
        except (ApprovalError, KeyError, ValueError, TypeError, ArithmeticError):
            matches = False
        if not matches or (
            booking["status"] != "CONFIRMED" and request.expires_at <= _now()
        ):
            request.status = "EXPIRED"
            reply = (
                "The verified offer changed or expired. "
                "Please verify the price again."
            )
            await self._save_outcome(request, reply)
            return {**self.public(request), "reply": reply}

        if booking["status"] == "CONFIRMED":
            request.consumed = True
            reply = "Your booking is confirmed."
            await self._save_outcome(request, reply)
            return {**self.public(request), "reply": reply, "booking": booking}

        body = {
            "confirmed": True,
            "approved_price_ceiling": float(request.final_price),
            "verification_version": str(request.verification_version),
        }
        for attempt in range(3):
            try:
                result = await booking_client.request(
                    "confirm_booking",
                    "POST",
                    f"/bookings/{request.booking_id}/confirm",
                    json_body=body,
                )
                break
            except ToolError as exc:
                if exc.failure_kind != "transient":
                    request.status = "EXPIRED"
                    reply = (
                        "The booking could not be confirmed with this offer. "
                        "Please verify it again."
                    )
                    await self._save_outcome(request, reply)
                    return {**self.public(request), "reply": reply}
                if attempt == 2:
                    raise ApprovalExecutionError(
                        "Could not confirm the booking. Please retry this approval."
                    ) from exc
                await asyncio.sleep(0.25 * 2 ** attempt)
        request.consumed = True
        reply = "Your booking is confirmed."
        await self._save_outcome(request, reply)
        return {**self.public(request), "reply": reply, "booking": result["booking"]}

    async def _save_outcome(self, request: ApprovalRequest, reply: str) -> None:
        """Commit the resolution and one visible chat reply together."""
        self.db.add(
            ChatMessage(
                chat_session_id=request.chat_session_id,
                role=MessageRole.ASSISTANT.value,
                content=reply,
            )
        )
        await self.db.commit()

    async def latest_decision(
        self, *, chat_session_id: uuid.UUID, user_id: str, booking_id: uuid.UUID
    ) -> dict | None:
        request = await self.repo.latest_for_booking(
            chat_session_id, user_id, booking_id
        )
        if request is None:
            return None
        result = self.public(request)
        if result["status"] == "PENDING" and request.expires_at <= _now():
            result["status"] = "EXPIRED"
        result["consumed"] = request.consumed
        return result
