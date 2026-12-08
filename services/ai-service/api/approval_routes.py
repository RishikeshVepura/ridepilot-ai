"""Approval decisions authorized by an opaque capability token."""

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_session
from infra.stream_publisher import stream_publisher
from services.approval_service import (
    ApprovalError,
    ApprovalExecutionError,
    ApprovalService,
)

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


class DecisionRequest(BaseModel):
    capability_token: str
    decision: str


@router.get("/{request_id}")
async def get_approval(
    request_id: uuid.UUID,
    x_approval_token: str = Header(),
    db: AsyncSession = Depends(get_session),
) -> dict:
    try:
        request = await ApprovalService(db).get_with_token(request_id, x_approval_token)
        return ApprovalService.public(request)
    except ApprovalError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{request_id}/decision")
async def decide_approval(
    request_id: uuid.UUID,
    body: DecisionRequest,
    db: AsyncSession = Depends(get_session),
) -> dict:
    try:
        result = await ApprovalService(db).decide(
            request_id, body.capability_token, body.decision
        )
        if result.get("booking", {}).get("status") == "CONFIRMED":
            await stream_publisher.push_booking_update(
                result["booking"]["user_id"],
                uuid.UUID(result["booking"]["chat_session_id"]),
                result["booking_id"],
                "CONFIRMED",
            )
        return result
    except ApprovalError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ApprovalExecutionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
