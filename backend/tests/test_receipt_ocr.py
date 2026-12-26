import asyncio
from uuid import UUID

RECEIPT_TEXT = """CORNER MARKET
2026-10-05
MILK 2L 5.49
BREAD 3.29
TOTAL 8.78 CAD
"""


def run_worker_until_idle() -> None:
    from app.core.database import engine
    from app.core.redis import redis_client
    from app.workers.ocr_worker import process_once

    async def drain():
        try:
            while await process_once():
                pass
        finally:
            await engine.dispose()
            await redis_client.aclose()

    asyncio.run(drain())


def test_recognised_values_show_before_confirmation(make_user):
    user = make_user("ocr")
    older = user.data(user.post("/receipts/upload", files={"file": ("old.txt", b"OLD SHOP\nTOTAL 1.00", "text/plain")}, data={"purchase_date": "2026-01-01", "merchant": "Typed By Me"}))
    fresh = user.data(user.post("/receipts/upload", files={"file": ("r.txt", RECEIPT_TEXT.encode(), "text/plain")}))
    assert fresh["ocr_status"] == "pending"

    listed = user.data(user.get("/receipts"))
    assert listed[0]["id"] in {fresh["id"], older["id"]} and {item["ocr_status"] for item in listed} == {"pending"}

    run_worker_until_idle()

    receipts = {item["id"]: item for item in user.data(user.get("/receipts"))}
    recognised = receipts[fresh["id"]]
    assert recognised["ocr_status"] == "completed"  # still waiting for the user's review
    assert recognised["merchant"]
    assert recognised["amount"] is not None
    assert recognised["purchase_date"] == "2026-10-05"
    # A value the user typed before recognition is never replaced.
    assert receipts[older["id"]]["merchant"] == "Typed By Me"

    tasks = user.data(user.get(f"/receipts/{fresh['id']}/ocr"))
    confirmed = user.data(user.post(f"/receipts/{fresh['id']}/ocr/{tasks[0]['id']}/confirm", json={"merchant": "Corner Market"}))
    assert confirmed["status"] == "confirmed"
    after = {item["id"]: item for item in user.data(user.get("/receipts"))}[fresh["id"]]
    assert after["merchant"] == "Corner Market" and after["ocr_status"] == "confirmed"


def test_text_files_with_zero_bytes_are_recognised(make_user):
    user = make_user("ocrzero")
    notepad_unicode = b"\xff\xfe" + RECEIPT_TEXT.encode("utf-16-le")
    with_zero_bytes = RECEIPT_TEXT.encode().replace(b"MILK", b"MI\x00LK") + b"\x00\x00"
    first = user.data(user.post("/receipts/upload", files={"file": ("unicode.txt", notepad_unicode, "text/plain")}))
    second = user.data(user.post("/receipts/upload", files={"file": ("zeros.txt", with_zero_bytes, "text/plain")}))

    run_worker_until_idle()

    receipts = {item["id"]: item for item in user.data(user.get("/receipts"))}
    for receipt_id in (first["id"], second["id"]):
        assert receipts[receipt_id]["ocr_status"] == "completed"
        assert receipts[receipt_id]["purchase_date"] == "2026-10-05"
    raw_text = user.data(user.get(f"/receipts/{first['id']}/ocr"))[0]["raw_text"]
    assert "CORNER MARKET" in raw_text and "\x00" not in raw_text


def test_a_task_the_database_rejects_fails_once_and_the_queue_moves_on(make_user, monkeypatch):
    from app.models.ocr_task import OcrTask
    from app.workers import ocr_worker

    user = make_user("ocrfail")
    bad = user.data(user.post("/receipts/upload", files={"file": ("bad.txt", RECEIPT_TEXT.encode(), "text/plain")}))
    real = ocr_worker.process_receipt_ocr_task
    calls = []

    async def rejected_by_database(session, task):
        calls.append(task.id)
        if len(calls) > 1:
            return await real(session, task)
        ocr_task = await session.get(OcrTask, UUID(task.payload_json["ocr_task_id"]))
        ocr_task.raw_text = "zero\x00byte"
        await session.flush()

    monkeypatch.setattr(ocr_worker, "process_receipt_ocr_task", rejected_by_database)
    run_worker_until_idle()
    assert len(calls) == 1  # failed once, not picked up again
    assert {item["id"]: item for item in user.data(user.get("/receipts"))}[bad["id"]]["ocr_status"] == "failed"

    good = user.data(user.post("/receipts/upload", files={"file": ("good.txt", RECEIPT_TEXT.encode(), "text/plain")}))
    run_worker_until_idle()
    assert {item["id"]: item for item in user.data(user.get("/receipts"))}[good["id"]]["ocr_status"] == "completed"
