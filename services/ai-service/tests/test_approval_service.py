"""Decision-path tests for the booking confirmation approval gate."""

import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from models.approval_models import ApprovalRequest
from services.approval_service import ApprovalService


class ApprovalServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = AsyncMock()
        self.service = ApprovalService(self.db)
        self.request = ApprovalRequest(
            id=uuid.uuid4(),
            chat_session_id=uuid.uuid4(),
            user_id="rider",
            capability_hash="hash",
            booking_id=uuid.uuid4(),
            provider="uber",
            ride_type="UberX",
            final_price=Decimal("27.50"),
            currency="USD",
            verification_version=uuid.uuid4(),
            status="PENDING",
            consumed=False,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        self.service.get_with_token = AsyncMock(return_value=self.request)
        self.service._save_outcome = AsyncMock()

    def booking(self, **changes: object) -> dict:
        """An authoritative booking matching the pending offer."""
        booking = {
            "id": str(self.request.booking_id),
            "chat_session_id": str(self.request.chat_session_id),
            "user_id": self.request.user_id,
            "provider": self.request.provider,
            "ride_type": self.request.ride_type,
            "final_price": 27.50,
            "currency": "USD",
            "verification_version": str(self.request.verification_version),
            "status": "FINAL_PRICE_VERIFIED",
        }
        booking.update(changes)
        return booking

    async def test_denial_never_calls_booking_service(self) -> None:
        with patch("services.approval_service.booking_client.request") as backend:
            result = await self.service.decide(self.request.id, "token", "DENIED")

        self.assertEqual(result["status"], "DENIED")
        self.assertIn("Nothing was booked", result["reply"])
        backend.assert_not_called()
        self.service._save_outcome.assert_awaited_once()

    async def test_changed_offer_cannot_be_confirmed(self) -> None:
        with patch(
            "services.approval_service.booking_client.request",
            new_callable=AsyncMock,
            return_value=self.booking(final_price=30.00),
        ) as backend:
            result = await self.service.decide(self.request.id, "token", "APPROVED")

        self.assertEqual(result["status"], "EXPIRED")
        self.assertFalse(self.request.consumed)
        self.assertEqual(backend.await_count, 1)  # Read only; no confirmation.

    async def test_approved_offer_confirms_with_saved_price_and_version(self) -> None:
        confirmed = self.booking(status="CONFIRMED")
        with patch(
            "services.approval_service.booking_client.request",
            new_callable=AsyncMock,
            side_effect=[self.booking(), {"booking": confirmed}],
        ) as backend:
            result = await self.service.decide(self.request.id, "token", "APPROVED")

        self.assertTrue(self.request.consumed)
        self.assertEqual(result["booking"]["status"], "CONFIRMED")
        self.assertEqual(backend.await_count, 2)
        body = backend.await_args.kwargs["json_body"]
        self.assertEqual(body["approved_price_ceiling"], 27.50)
        self.assertEqual(
            body["verification_version"], str(self.request.verification_version)
        )

    async def test_confirmed_lower_price_after_lost_response(self) -> None:
        self.request.status = "APPROVED"
        with patch(
            "services.approval_service.booking_client.request",
            new_callable=AsyncMock,
            return_value=self.booking(status="CONFIRMED", final_price=25.00),
        ) as backend:
            result = await self.service.decide(self.request.id, "token", "APPROVED")

        self.assertTrue(self.request.consumed)
        self.assertEqual(result["booking"]["status"], "CONFIRMED")
        self.assertEqual(backend.await_count, 1)


if __name__ == "__main__":
    unittest.main()
