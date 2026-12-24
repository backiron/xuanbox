from fastapi import APIRouter
from sqlalchemy import select, text

from app.core.database import AsyncSessionLocal
from app.core.redis import redis_client
from app.core.responses import success_response
from app.models.file_asset import FileAsset
from app.services.encryption_service import unwrap_file_key

router = APIRouter()


@router.get("")
async def health_check() -> dict:
    database_status = "ok"
    redis_status = "ok"

    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        database_status = "error"

    try:
        await redis_client.ping()
    except Exception:
        redis_status = "error"

    # A wrong MASTER_KEY otherwise shows up only when someone opens a file: try one stored file key.
    encryption_status = "unchecked"
    if database_status == "ok":
        try:
            async with AsyncSessionLocal() as session:
                wrapped_key = await session.scalar(select(FileAsset.encrypted_file_key).order_by(FileAsset.created_at).limit(1))
            if wrapped_key is not None:
                unwrap_file_key(wrapped_key)
                encryption_status = "ok"
        except Exception:
            encryption_status = "error"

    overall_status = "ok" if database_status == "ok" and redis_status == "ok" and encryption_status != "error" else "degraded"

    return success_response(
        data={
            "status": overall_status,
            "api": "ok",
            "database": database_status,
            "redis": redis_status,
            "encryption": encryption_status,
        }
    )
