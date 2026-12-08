"""Approval persistence queries."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.approval_models import ApprovalRequest


class ApprovalRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_locked(self, request_id: uuid.UUID) -> ApprovalRequest | None:
        result = await self.db.execute(
            select(ApprovalRequest)
            .where(ApprovalRequest.id == request_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def latest_for_booking(
        self,
        chat_session_id: uuid.UUID,
        user_id: str,
        booking_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> ApprovalRequest | None:
        statement = (
            select(ApprovalRequest)
            .where(
                ApprovalRequest.chat_session_id == chat_session_id,
                ApprovalRequest.user_id == user_id,
                ApprovalRequest.booking_id == booking_id,
            )
            .order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
            .limit(1)
        )
        if lock:
            statement = statement.with_for_update()
        result = await self.db.execute(statement)
        return result.scalar_one_or_none()
