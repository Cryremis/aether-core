# backend/app/api/routes/health.py
import asyncio
import logging

from fastapi import APIRouter, HTTPException

from app.core.config import settings
from app.sandbox.runner import sandbox_runner
from app.schemas.common import ApiResponse
from app.services.lifecycle_service import lifecycle_service

router = APIRouter(prefix="/api/v1/health", tags=["health"])


@router.get("")
async def health() -> ApiResponse:
    """健康检查。"""

    return ApiResponse(
        message="AetherCore backend is running",
        data={"sandbox": {"mode": "worker"} if settings.clustered else await sandbox_runner.check_status()},
    )


@router.get("/ready")
async def readiness() -> dict[str, bool]:
    available = lifecycle_service.ready and not lifecycle_service.draining
    if available and settings.clustered:
        from app.cluster.membership import ready

        try:
            available = await asyncio.wait_for(asyncio.to_thread(ready), timeout=2)
        except Exception:
            logging.getLogger(__name__).warning("Cluster readiness probe failed", exc_info=True)
            available = False
    if not available:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return {"ready": True}
