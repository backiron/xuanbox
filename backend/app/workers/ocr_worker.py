import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.backup_task import BackupTask
from app.models.document_intelligence import DocumentIntelligenceTask
from app.models.ocr_task import OcrTask
from app.models.receipt import Receipt
from app.models.user import User
from app.models.worker_task import WorkerTask
from app.services.backup_service import create_backup
from app.services.drop_service import cleanup_expired_messages
from app.services.document_intelligence_service import DOCUMENT_EXTRACT_TASK_TYPE, process_document_extract_task
from app.services.ocr_service import OCR_TASK_TYPE, process_receipt_ocr_task
from app.services.photo_note_service import PHOTO_NOTE_TASK_TYPE, process_photo_note_task
from app.services.search_index_service import SEARCH_INDEX_TASK_TYPE, process_search_index_task
from app.services.system_settings_service import get_auto_backup_enabled
from app.services.worker_service import claim_next_worker_task, mark_task_failed

logger = logging.getLogger("xuanbox.worker")


async def process_once() -> bool:
    async with AsyncSessionLocal() as session:
        task = await claim_next_worker_task(session)
        if task is None:
            await session.commit()
            return False
        task_id = task.id
        try:
            if task.task_type == OCR_TASK_TYPE:
                await process_receipt_ocr_task(session, task)
            elif task.task_type == DOCUMENT_EXTRACT_TASK_TYPE:
                await process_document_extract_task(session, task)
            elif task.task_type == PHOTO_NOTE_TASK_TYPE:
                await process_photo_note_task(session, task)
            elif task.task_type == SEARCH_INDEX_TASK_TYPE:
                await process_search_index_task(session, task)
            else:
                await mark_task_failed(session, task, f"Unknown task type: {task.task_type}")
            await session.commit()
        except Exception as exc:
            logger.exception("Worker task failed: %s", task_id)
            # The failed transaction also held the claim, so without this the task would be picked up again forever.
            await session.rollback()
            await record_task_failure(session, task_id, str(exc))
            await session.commit()
        return True


async def record_task_failure(session, task_id, message: str) -> None:
    """Mark a task, and the record the user sees for it, as failed in a clean transaction."""
    message = message.replace("\x00", "")
    task = await session.get(WorkerTask, task_id, populate_existing=True)
    if task is None:
        return
    now = datetime.now(UTC)
    payload = task.payload_json or {}
    task.attempts += 1
    task.started_at = task.started_at or now
    if task.task_type == OCR_TASK_TYPE and payload.get("ocr_task_id"):
        ocr_task = await session.get(OcrTask, UUID(payload["ocr_task_id"]), populate_existing=True)
        if ocr_task is not None:
            ocr_task.status = "failed"
            ocr_task.error_message = message
            ocr_task.finished_at = now
            receipt = await session.get(Receipt, ocr_task.receipt_id, populate_existing=True)
            if receipt is not None:
                receipt.ocr_status = "failed"
    elif task.task_type == DOCUMENT_EXTRACT_TASK_TYPE and payload.get("document_intelligence_task_id"):
        document_task = await session.get(
            DocumentIntelligenceTask, UUID(payload["document_intelligence_task_id"]), populate_existing=True
        )
        if document_task is not None:
            document_task.status = "failed"
            document_task.error_message = message
            document_task.finished_at = now
    await mark_task_failed(session, task, message)


async def run_scheduled_backup_if_due() -> None:
    if settings.BACKUP_SCHEDULE_HOURS <= 0:
        return
    async with AsyncSessionLocal() as session:
        if not await get_auto_backup_enabled(session):
            return
        cutoff = datetime.now(UTC) - timedelta(hours=settings.BACKUP_SCHEDULE_HOURS)
        recent = await session.scalar(
            select(BackupTask)
            .where(BackupTask.backup_type == "scheduled", BackupTask.status == "completed", BackupTask.finished_at >= cutoff)
            .order_by(BackupTask.finished_at.desc())
            .limit(1)
        )
        if recent is not None:
            return
        actor = await session.scalar(
            select(User)
            .where(User.status == "active", User.role.in_(("owner", "admin")))
            .order_by(User.created_at.asc())
            .limit(1)
        )
        if actor is None:
            return
        backup = await create_backup(session, actor, backup_type="scheduled")
        logger.info("Scheduled backup %s finished with status %s", backup.id, backup.status)


async def scheduled_backup_loop() -> None:
    while True:
        try:
            await run_scheduled_backup_if_due()
        except Exception:
            logger.exception("Scheduled backup check failed")
        await asyncio.sleep(3600)


async def drop_cleanup_loop() -> None:
    while True:
        try:
            async with AsyncSessionLocal() as session:
                removed = await cleanup_expired_messages(session)
            if removed:
                logger.info("Removed %s expired XuanDrop messages", removed)
        except Exception:
            logger.exception("XuanDrop cleanup failed")
        await asyncio.sleep(600)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("XuanBox worker started")
    asyncio.create_task(scheduled_backup_loop())
    asyncio.create_task(drop_cleanup_loop())
    while True:
        try:
            processed = await process_once()
        except Exception:
            # One bad task or a database hiccup must not stop recognition, backups and cleanup for everyone.
            logger.exception("Worker loop error")
            processed = False
        await asyncio.sleep(0.25 if processed else 2.0)


if __name__ == "__main__":
    asyncio.run(main())
