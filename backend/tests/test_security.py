import io
import os
import subprocess
import sys
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.conftest import BASE_URL

OWNER = {"username_or_email": "owner", "password": "owner-password-123"}


def admin_headers(credentials=OWNER) -> dict:
    response = httpx.post(f"{BASE_URL}/auth/admin-login", json=credentials)
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['data']['access_token']}"}


def user_id(device) -> str:
    return device.data(device.get("/auth/me"))["id"]


def upload_file(device, content: bytes = b"private family document") -> str:
    return device.data(device.post("/files/upload", files={"file": ("secret.txt", content, "text/plain")}))["id"]


# ---------------------------------------------------------------- sharing


def test_share_for_one_person_is_not_a_public_link(make_user):
    owner, recipient, stranger = make_user("so"), make_user("sr"), make_user("ss")
    file_id = upload_file(owner)
    share = owner.data(owner.post("/shares", json={"target_type": "file", "target_id": file_id, "shared_with_username": recipient.username}))
    assert share["public_token"] is None

    token = None
    for item in owner.data(owner.get("/shares", params={"mode": "created"})):
        assert item["public_token"] is None
    # Even with the internal token, the public endpoints refuse a person-to-person share.
    import psycopg

    from app.core.config import settings

    with psycopg.connect(settings.sync_database_url.replace("postgresql+psycopg", "postgresql")) as connection:
        stored = connection.execute("select public_token from shares where id = %s", (share["id"],)).fetchone()[0]
    from app.services.encryption_service import decrypt_text

    token = decrypt_text(stored, "shares.public_token")
    assert stored.startswith("xbt1:") and token != stored
    assert httpx.get(f"{BASE_URL}/public-share/{token}").status_code == 404
    assert httpx.get(f"{BASE_URL}/public-share/{token}/download").status_code == 404

    received = recipient.get(f"/shares/received/{share['id']}/download")
    assert received.status_code == 200 and received.content == b"private family document"
    assert stranger.get(f"/shares/received/{share['id']}/download").status_code == 404
    assert owner.post("/shares", json={"target_type": "file", "target_id": file_id, "shared_with_username": owner.username}).status_code == 400


def test_public_links_always_expire_and_run_out(make_user):
    owner = make_user("pl")
    file_id = upload_file(owner)
    share = owner.data(owner.post("/shares", json={"target_type": "file", "target_id": file_id}))
    assert share["expires_at"] and share["max_downloads"] == 3

    far = (datetime.now(UTC) + timedelta(days=60)).isoformat()
    assert owner.post("/shares", json={"target_type": "file", "target_id": file_id, "expires_at": far}).status_code == 400
    assert owner.post("/shares", json={"target_type": "file", "target_id": file_id, "max_downloads": 500}).status_code == 400
    assert owner.patch(f"/shares/{share['id']}", json={"expires_at": None}).status_code == 400
    assert owner.patch(f"/shares/{share['id']}", json={"max_downloads": None}).status_code == 400
    assert owner.patch(f"/shares/{share['id']}", json={"max_downloads": 10}).status_code == 200


def test_share_password_is_rate_limited_and_never_taken_from_the_url(make_user):
    owner = make_user("pw")
    file_id = upload_file(owner)
    share = owner.data(owner.post("/shares", json={"target_type": "file", "target_id": file_id, "password": "open-sesame"}))
    token = share["public_token"]

    assert httpx.get(f"{BASE_URL}/public-share/{token}/download", params={"password": "open-sesame"}).status_code == 403
    codes = [httpx.post(f"{BASE_URL}/public-share/{token}/verify-password", json={"password": "wrong"}).status_code for _ in range(9)]
    assert codes[:8] == [403] * 8 and codes[8] == 429
    # Locked out even with the right password until the window passes.
    assert httpx.post(f"{BASE_URL}/public-share/{token}/verify-password", json={"password": "open-sesame"}).status_code == 429


# ---------------------------------------------------------------- accounts


def test_login_is_throttled_per_account(make_user):
    device = make_user("lg")
    for _ in range(8):
        assert httpx.post(f"{BASE_URL}/auth/login", json={"username_or_email": device.username, "password": "nope"}).status_code == 401
    blocked = httpx.post(f"{BASE_URL}/auth/login", json={"username_or_email": device.username, "password": device.password})
    assert blocked.status_code == 429


def test_signed_out_access_token_stops_working_immediately(make_user):
    device = make_user("so")
    assert device.get("/auth/me").status_code == 200
    httpx.post(f"{BASE_URL}/auth/logout", headers=device.headers, json={"refresh_token": device.tokens["refresh_token"]}).raise_for_status()
    assert device.get("/auth/me").status_code == 401
    assert device.get("/files").status_code == 401


def test_admins_cannot_take_over_the_owner(make_user):
    owner = admin_headers()
    helper = make_user("adm")
    target = make_user("tgt")
    users = httpx.get(f"{BASE_URL}/admin/users", headers=owner).json()["data"]
    ids = {user["username"]: user["id"] for user in users}
    owner_id = ids["owner"]

    assert httpx.patch(f"{BASE_URL}/admin/users/{ids[helper.username]}", headers=owner, json={"role": "admin"}).status_code == 200
    admin = admin_headers({"username_or_email": helper.username, "password": helper.password})

    assert httpx.patch(f"{BASE_URL}/admin/users/{ids[target.username]}", headers=admin, json={"role": "owner"}).status_code == 403
    assert httpx.patch(f"{BASE_URL}/admin/users/{ids[target.username]}", headers=admin, json={"role": "admin"}).status_code == 403
    assert httpx.patch(f"{BASE_URL}/admin/users/{ids[helper.username]}", headers=admin, json={"role": "owner"}).status_code == 403
    assert httpx.patch(f"{BASE_URL}/admin/users/{owner_id}", headers=admin, json={"status": "disabled"}).status_code == 403
    assert httpx.patch(f"{BASE_URL}/admin/users/{owner_id}", headers=admin, json={"role": "user"}).status_code == 403
    # Admins still manage ordinary accounts.
    assert httpx.patch(f"{BASE_URL}/admin/users/{ids[target.username]}", headers=admin, json={"plan": "pro"}).status_code == 200
    # The owner cannot demote themselves into a system without an owner.
    assert httpx.patch(f"{BASE_URL}/admin/users/{owner_id}", headers=owner, json={"role": "user"}).status_code == 400


def test_forwarded_headers_are_only_trusted_from_a_proxy():
    from app.core.rate_limit import client_ip

    def request(peer, headers):
        return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)

    assert client_ip(request("8.8.8.8", {"x-forwarded-for": "1.2.3.4"})) == "8.8.8.8"
    assert client_ip(request("172.21.0.5", {"x-forwarded-for": "198.51.100.7, 172.21.0.1"})) == "198.51.100.7"
    assert client_ip(request("172.21.0.5", {"cf-connecting-ip": "198.51.100.8", "x-real-ip": "172.20.0.2"})) == "198.51.100.8"


# ---------------------------------------------------------------- receipts


@pytest.mark.parametrize(
    ("text", "purchase", "ai_value", "expected"),
    [
        ("Returns accepted within 90 days", "2026-10-02", "2027-10-02", "2026-12-31"),
        ("Exchange for unworn merchandise: 30 Days", "2026-10-03", None, "2026-11-02"),
        ("LIMITED WARRANTY 2 years parts and labour", "2026-03-15", "2027-03-15", "2028-03-15"),
        ("12 month limited warranty", "2026-01-31", None, "2027-01-31"),
        ("Thank you for shopping", "2026-01-31", "2026-02-28", "2026-02-28"),
    ],
)
def test_warranty_dates_are_computed_in_code(text, purchase, ai_value, expected):
    from app.services.ocr_service import _refine_receipt_fields

    refined = _refine_receipt_fields(text, {"purchase_date": purchase, "warranty_until": ai_value})
    assert refined["warranty_until"] == expected


# ---------------------------------------------------------------- hardening (2026-12)


def test_high_sensitive_document_is_not_downloadable_as_a_plain_file(make_user):
    device = make_user("hs")
    file_id = upload_file(device, b"passport scan")
    document = device.data(device.post(f"/documents/from-file/{file_id}", json={"title": "Passport", "security_level": "high_sensitive"}))

    plain = device.get(f"/files/{file_id}/download")
    assert plain.status_code == 403 and plain.json()["error_code"] == "document_reauth_required"
    assert device.get(f"/documents/{document['id']}/download").status_code == 403
    confirmed = device.get(f"/documents/{document['id']}/download", headers={"X-Document-Password": device.password})
    assert confirmed.status_code == 200 and confirmed.content == b"passport scan"

    ordinary = upload_file(device, b"shopping list")
    assert device.get(f"/files/{ordinary}/download").status_code == 200


def test_logout_without_refresh_token_ends_the_session(make_user):
    device = make_user("lo")
    other = device.another_device("second")
    assert other.get("/auth/me").status_code == 200
    assert other.post("/auth/logout").status_code == 200
    assert other.get("/auth/me").status_code == 401
    assert device.get("/auth/me").status_code == 200


def test_logout_with_an_outdated_refresh_token_still_ends_the_session(make_user):
    """The page may send the refresh token it got at sign-in, after that token has been exchanged."""
    device = make_user("ls").another_device("tab")
    first = device.tokens["refresh_token"]
    current = httpx.post(f"{BASE_URL}/auth/refresh", json={"refresh_token": first}).json()["data"]
    headers = {"Authorization": f"Bearer {current['access_token']}"}

    assert httpx.post(f"{BASE_URL}/auth/logout", json={"refresh_token": first}, headers=headers).status_code == 200
    assert httpx.get(f"{BASE_URL}/auth/me", headers=headers).status_code == 401
    assert httpx.post(f"{BASE_URL}/auth/refresh", json={"refresh_token": current["refresh_token"]}).status_code == 401


def test_a_refresh_token_is_exchanged_once_under_parallel_requests(make_user):
    from concurrent.futures import ThreadPoolExecutor

    device = make_user("rf").another_device("tabs")
    body = {"refresh_token": device.tokens["refresh_token"]}
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(lambda _: httpx.post(f"{BASE_URL}/auth/refresh", json=body, timeout=30), range(8)))
    winners = [reply.json()["data"] for reply in replies if reply.status_code == 200]
    assert len(winners) == 1 and all(reply.status_code in (200, 401) for reply in replies), [reply.status_code for reply in replies]
    # The one new token still works, so the tab that won is not signed out later.
    assert httpx.post(f"{BASE_URL}/auth/refresh", json={"refresh_token": winners[0]["refresh_token"]}).status_code == 200


def test_download_link_dies_with_the_session_that_made_it(make_user):
    device = make_user("dl")
    other = device.another_device("second")
    thread = next(item for item in device.data(device.get("/drop/threads")) if item["kind"] == "self")["id"]
    message = device.data(device.post(f"/drop/threads/{thread}/files", files={"file": ("a.txt", b"for my other device", "text/plain")}))
    root = BASE_URL.removesuffix("/api/v1")

    link = other.data(other.post(f"/drop/messages/{message['id']}/download-link"))["url"]
    assert httpx.get(f"{root}{link}").content == b"for my other device"
    other.post("/auth/logout")
    assert httpx.get(f"{root}{link}").status_code == 403


def test_admin_reset_script_signs_the_account_out(server):
    import secrets as random

    name = f"reset{random.token_hex(4)}"
    env = {**os.environ, "ADMIN_USERNAME": name, "ADMIN_EMAIL": f"{name}@example.com", "ADMIN_PASSWORD": "first-password-123"}
    run = lambda: subprocess.run([sys.executable, "-m", "app.scripts.create_admin_user"], env=env, capture_output=True, text=True, timeout=60)  # noqa: E731
    created = run()
    assert created.returncode == 0, created.stderr
    headers = admin_headers({"username_or_email": name, "password": "first-password-123"})
    assert httpx.get(f"{BASE_URL}/admin/users", headers=headers).status_code == 200

    env["ADMIN_PASSWORD"] = "second-password-456"
    reset = run()
    assert reset.returncode == 0, reset.stderr
    assert httpx.get(f"{BASE_URL}/admin/users", headers=headers).status_code == 401
    assert httpx.get(f"{BASE_URL}/admin/users", headers=admin_headers({"username_or_email": name, "password": "second-password-456"})).status_code == 200


def test_placeholder_secrets_are_refused_outside_debug():
    from app.core.config import PLACEHOLDER_SECRETS, Settings

    good = {"JWT_SECRET_KEY": "a-real-random-jwt-secret-0123456789", "MASTER_KEY": "a-real-random-master-key-0123456789"}
    Settings(DEBUG=False, **good)
    for name in good:
        for placeholder in PLACEHOLDER_SECRETS:
            if len(placeholder) < 24:
                continue
            with pytest.raises(ValueError):
                Settings(DEBUG=False, **{**good, name: placeholder})
            Settings(DEBUG=True, **{**good, name: placeholder})
    assert Settings(DEBUG=False, BOOTSTRAP_TOKEN="  ", **good).BOOTSTRAP_TOKEN is None


def test_first_owner_needs_the_setup_token(server):
    import asyncio

    from app.core.errors import AppError
    from app.schemas.auth import BootstrapOwnerRequest
    from app.services import auth_service

    assert httpx.get(f"{BASE_URL}/auth/registration-settings").json()["data"]["bootstrap_token_required"] is True

    class EmptyDatabase:
        async def scalar(self, *_):
            return 0

    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.9"), headers={})
    payload = {"username": "intruder", "email": "intruder@example.com", "password": "intruder-password-1"}

    async def attempts() -> list[str]:
        from app.core.redis import redis_client

        codes = []
        try:
            for token in (None, "not-the-token-0123456789"):
                try:
                    await auth_service.bootstrap_owner(EmptyDatabase(), BootstrapOwnerRequest(**payload, bootstrap_token=token), request)
                    codes.append("created")
                except AppError as refused:
                    codes.append(refused.error_code)
        finally:
            await redis_client.aclose()
        return codes

    assert asyncio.run(attempts()) == ["bootstrap_token_invalid", "bootstrap_token_invalid"]


def test_health_reports_whether_stored_keys_open(make_user):
    upload_file(make_user("he"), b"anything")
    health = httpx.get(f"{BASE_URL}/health").json()["data"]
    assert health["encryption"] == "ok" and health["status"] == "ok"


# ---------------------------------------------------------------- hardening, second round (2026-12)


def database_value(sql: str, *params):
    import psycopg

    from app.core.config import settings

    with psycopg.connect(settings.sync_database_url.replace("postgresql+psycopg", "postgresql")) as connection:
        return connection.execute(sql, params).fetchone()[0]


def test_high_sensitive_document_cannot_be_shared(make_user):
    owner = make_user("sh")
    early = upload_file(owner, b"shared before it became sensitive")
    link = owner.data(owner.post("/shares", json={"target_type": "file", "target_id": early}))["public_token"]
    assert httpx.get(f"{BASE_URL}/public-share/{link}/download").status_code == 200
    owner.data(owner.post(f"/documents/from-file/{early}", json={"title": "Will", "security_level": "high_sensitive"}))
    assert httpx.get(f"{BASE_URL}/public-share/{link}/download").status_code == 404

    refused = owner.post("/shares", json={"target_type": "file", "target_id": early})
    assert refused.status_code == 403 and refused.json()["error_code"] == "share_denied_for_sensitive"


def test_link_tokens_are_stored_encrypted_and_links_still_work(make_user):
    owner = make_user("tk")
    file_id = upload_file(owner, b"for the link")
    share = owner.data(owner.post("/shares", json={"target_type": "file", "target_id": file_id}))
    stored = database_value("select public_token from shares where id = %s", share["id"])
    assert stored.startswith("xbt1:") and share["public_token"] not in stored
    assert httpx.get(f"{BASE_URL}/public-share/{share['public_token']}/download").content == b"for the link"
    listed = next(item for item in owner.data(owner.get("/shares", params={"mode": "created"})) if item["id"] == share["id"])
    assert listed["public_token"] == share["public_token"]

    drop = owner.data(owner.post("/drop/sessions", json={"title": "Desk", "expires_in_minutes": 5}))
    stored = database_value("select public_token from transfer_sessions where id = %s", drop["id"])
    assert stored.startswith("xbt1:") and drop["token"] not in stored
    assert next(item for item in owner.data(owner.get("/drop/sessions")) if item["id"] == drop["id"])["token"] == drop["token"]
    upload = httpx.post(f"{BASE_URL}/drop/public/{drop['token']}/upload", files={"file": ("a.txt", b"qr", "text/plain")})
    assert upload.status_code == 200


def test_download_limit_holds_under_parallel_requests(make_user):
    from concurrent.futures import ThreadPoolExecutor

    owner = make_user("pl")
    file_id = upload_file(owner, b"only once")
    share = owner.data(owner.post("/shares", json={"target_type": "file", "target_id": file_id, "max_downloads": 1}))
    url = f"{BASE_URL}/public-share/{share['public_token']}/download"
    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(lambda _: httpx.get(url, timeout=30).status_code, range(8)))
    assert codes.count(200) == 1, codes
    assert database_value("select download_count from shares where id = %s", share["id"]) == 1


def test_public_qr_upload_is_limited_and_closed_for_disabled_owners(make_user):
    import asyncio

    owner = make_user("qr")
    drop = owner.data(owner.post("/drop/sessions", json={"title": "Desk", "expires_in_minutes": 5}))
    url = f"{BASE_URL}/drop/public/{drop['token']}/upload"
    try:
        codes = [httpx.post(url, files={"file": ("a.txt", b"x", "text/plain")}, timeout=30).status_code for _ in range(62)]
        assert codes.count(200) <= 60 and codes[-1] == 429, codes[-5:]
    finally:
        async def forget():
            from app.core.redis import redis_client

            try:
                for key in await redis_client.keys("xb:rl:drop-public-*"):
                    await redis_client.delete(key)
            finally:
                await redis_client.aclose()

        asyncio.run(forget())

    second = owner.data(owner.post("/drop/sessions", json={"title": "Desk 2", "expires_in_minutes": 5}))
    patched = httpx.patch(f"{BASE_URL}/admin/users/{user_id(owner)}", json={"status": "disabled"}, headers=admin_headers())
    assert patched.status_code == 200, patched.text
    closed = httpx.post(f"{BASE_URL}/drop/public/{second['token']}/upload", files={"file": ("a.txt", b"x", "text/plain")})
    assert closed.status_code == 404


def test_legacy_drop_event_stream_needs_a_live_session_and_no_url_token(make_user):
    device = make_user("ev").another_device("tab")
    drop = device.data(device.post("/drop/sessions", json={"title": "Desk", "expires_in_minutes": 5}))
    url = f"{BASE_URL}/drop/sessions/{drop['id']}/events"
    token = device.headers["Authorization"].removeprefix("Bearer ")
    assert httpx.get(url, params={"access_token": token}).status_code == 401

    cookies = {"xb_drop_events_token": token}
    with httpx.stream("GET", url, cookies=cookies, timeout=10) as stream:
        assert stream.status_code == 200
    device.post("/auth/logout")
    assert httpx.get(url, cookies=cookies).status_code == 401


def test_rate_limits_refuse_when_counters_are_unreachable(monkeypatch):
    import asyncio

    from app.core import rate_limit
    from app.core.errors import AppError

    class Down:
        async def get(self, *_):
            raise ConnectionError("redis is down")

    monkeypatch.setattr(rate_limit, "redis_client", Down())
    for call in (rate_limit.guard(("login:someone", 5)), rate_limit.hit("drop-public-ip:1.2.3.4", 5, 60)):
        with pytest.raises(AppError) as refused:
            asyncio.run(call)
        assert refused.value.status_code == 503


# ---------------------------------------------------------------- backups (last: restores the database)


def test_backups_are_encrypted_complete_pruned_and_restorable(make_user):
    from app.services.backup_crypto import decrypt_file
    from app.services.backup_service import BACKUP_KEEP, backup_tables

    owner = admin_headers()
    device = make_user("bk")
    upload_file(device, b"backup me please")
    # A parent renamed after its child exists is stored after the child; the restore must still put it first.
    parent = device.data(device.post("/folders", json={"name": "parent"}))
    child = device.data(device.post("/folders", json={"name": "child", "parent_id": parent["id"]}))
    device.data(device.patch(f"/folders/{parent['id']}", json={"name": "parent renamed"}))
    # XuanDrop attachments live outside encrypted_files; a restored message must still open.
    drop_thread = next(thread for thread in device.data(device.get("/drop/threads")) if thread["kind"] == "self")["id"]
    drop_message = device.data(device.post(f"/drop/threads/{drop_thread}/files", files={"file": ("note.txt", b"sent to myself", "text/plain")}))
    unfinished = Path(os.environ["STORAGE_ROOT"]) / "encrypted_drop" / "_uploads" / "half-received.part"
    unfinished.parent.mkdir(parents=True, exist_ok=True)
    unfinished.write_bytes(b"x" * 16)
    users_before = len(httpx.get(f"{BASE_URL}/admin/users", headers=owner).json()["data"])

    for _ in range(BACKUP_KEEP + 1):
        backup = httpx.post(f"{BASE_URL}/admin/backups", headers=owner, timeout=60).json()["data"]
        assert backup["status"] == "completed", backup
    backups = httpx.get(f"{BASE_URL}/admin/backups", headers=owner).json()["data"]
    completed = [item for item in backups if item["status"] == "completed"]
    assert len(completed) == BACKUP_KEEP
    backup_dir = Path(os.environ["STORAGE_ROOT"]) / "backups"
    files = sorted(backup_dir.glob("*.xbenc"))
    assert len(files) == BACKUP_KEEP

    latest = Path(completed[0]["backup_path"])
    raw = latest.read_bytes()
    assert device.username.encode() not in raw and b"database_export" not in raw

    plain = latest.with_suffix(".check.tar.gz")
    decrypt_file(latest, plain)
    with tarfile.open(plain, "r:gz") as archive:
        names = archive.getnames()
        export = archive.extractfile("database_export.json").read()
    plain.unlink()
    assert "encrypted_files" in names
    assert any(name.startswith("encrypted_drop/") for name in names)
    assert not any("_uploads" in name for name in names)
    for table in ("drop_messages", "inbox_items", "system_settings", "messages", "document_profiles"):
        assert f'"{table}"'.encode() in export, table
    assert set(backup_tables()) >= {"users", "drop_contacts", "document_text_chunks"}

    tampered = latest.with_name("tampered.xbenc")
    data = bytearray(raw)
    data[len(data) // 2] ^= 0xFF
    tampered.write_bytes(bytes(data))
    with pytest.raises(Exception):
        decrypt_file(tampered, latest.with_name("tampered.tar.gz"))
    tampered.unlink()
    latest.with_name("tampered.tar.gz").unlink(missing_ok=True)

    restored = subprocess.run([sys.executable, "-m", "app.scripts.restore_backup", str(latest), "--yes"], capture_output=True, text=True, timeout=120)
    assert restored.returncode == 0, restored.stderr
    users_after = len(httpx.get(f"{BASE_URL}/admin/users", headers=admin_headers()).json()["data"])
    assert users_after == users_before
    device.login()
    files_after = device.data(device.get("/files"))
    assert any(item["original_filename"] == "secret.txt" for item in files_after)
    folders_after = {item["id"]: item for item in device.data(device.get("/folders")) + device.data(device.get("/folders", params={"parent_id": parent["id"]}))}
    assert folders_after[parent["id"]]["name"] == "parent renamed"
    assert folders_after[child["id"]]["parent_id"] == parent["id"]
    restored_attachment = device.get(f"/drop/messages/{drop_message['id']}/download")
    assert restored_attachment.status_code == 200 and restored_attachment.content == b"sent to myself"


def test_failed_restore_leaves_database_and_files_as_they_were(make_user):
    import json

    from app.services.backup_crypto import decrypt_file

    owner = admin_headers()
    device = make_user("fr")
    file_id = upload_file(device, b"still here after a failed restore")
    backup = httpx.post(f"{BASE_URL}/admin/backups", headers=owner, timeout=60).json()["data"]
    assert backup["status"] == "completed", backup
    later_file_id = upload_file(device, b"uploaded after the backup")

    storage_root = Path(os.environ["STORAGE_ROOT"])
    work = storage_root / "broken-restore"
    work.mkdir(exist_ok=True)
    plain = work / "plain.tar.gz"
    decrypt_file(Path(backup["backup_path"]), plain)
    with tarfile.open(plain, "r:gz") as archive:
        archive.extractall(work / "content")
    export_path = work / "content" / "database_export.json"
    export = json.loads(export_path.read_text(encoding="utf-8"))
    orphan = dict(export["folders"][0]) if export["folders"] else None
    assert orphan is not None
    orphan["id"] = "00000000-0000-4000-8000-000000000001"
    orphan["owner_id"] = "00000000-0000-4000-8000-000000000002"  # no such user: the insert must fail
    export["folders"].append(orphan)
    export_path.write_text(json.dumps(export), encoding="utf-8")
    broken = work / "broken.tar.gz"
    with tarfile.open(broken, "w:gz") as archive:
        for item in (work / "content").iterdir():
            archive.add(item, arcname=item.name)

    def stored() -> set[str]:
        return {str(path.relative_to(storage_root)) for path in (storage_root / "encrypted_files").rglob("*") if path.is_file()}

    before = stored()
    failed = subprocess.run([sys.executable, "-m", "app.scripts.restore_backup", str(broken), "--yes"], capture_output=True, text=True, timeout=120)
    assert failed.returncode != 0
    assert stored() == before
    assert not list(storage_root.glob("*.restore_new")) and not list(storage_root.glob("*.restore_old"))
    for wanted in (file_id, later_file_id):
        assert device.get(f"/files/{wanted}/download").status_code == 200


def test_restore_upgrades_link_tokens_from_older_backups():
    import hashlib

    from app.scripts.restore_backup import from_older_layout
    from app.services.encryption_service import decrypt_text

    shares = from_older_layout("shares", [{"id": "1", "public_token": "plain-share-token"}])
    assert shares[0]["token_hash"] == hashlib.sha256(b"plain-share-token").hexdigest()
    assert shares[0]["public_token"].startswith("xbt1:") and decrypt_text(shares[0]["public_token"], "shares.public_token") == "plain-share-token"
    current = [dict(shares[0])]
    assert from_older_layout("shares", [dict(shares[0])]) == current

    drops = from_older_layout("transfer_sessions", [{"id": "1", "public_token": "plain-drop"}, {"id": "2", "public_token": None}])
    assert decrypt_text(drops[0]["public_token"], "transfer_sessions.public_token") == "plain-drop" and drops[1]["public_token"] is None
    assert from_older_layout("notes", [{"id": "1"}]) == [{"id": "1"}]


def test_restore_orders_rows_parents_first():
    from app.scripts.restore_backup import parents_first, self_references

    assert ("parent_id", "id") in self_references("folders")
    rows = [
        {"id": "c", "parent_id": "b"},
        {"id": "b", "parent_id": "a"},
        {"id": "x", "parent_id": "gone"},
        {"id": "a", "parent_id": None},
    ]
    order = [row["id"] for row in parents_first(rows, [("parent_id", "id")])]
    assert order.index("a") < order.index("b") < order.index("c")
    assert sorted(order) == ["a", "b", "c", "x"]
    loop = [{"id": "p", "parent_id": "q"}, {"id": "q", "parent_id": "p"}]
    assert len(parents_first(loop, [("parent_id", "id")])) == 2
    assert parents_first(rows, []) == rows


def test_validation_errors_do_not_echo_input_or_code_locations(server):
    secret = "Sup3r-Secret-Value"
    missing = httpx.post(f"{BASE_URL}/auth/login", json={"password": secret})
    assert missing.status_code == 422
    body = missing.json()
    assert body["error_code"] == "validation_error" and body["message"] == "username_or_email: Field required"
    wrong_type = httpx.post(f"{BASE_URL}/auth/login", json={"username_or_email": {"x": secret}, "password": [secret]})
    broken = httpx.post(f"{BASE_URL}/auth/login", content=b'{"password": "' + secret.encode(), headers={"Content-Type": "application/json"})
    for response in (missing, wrong_type, broken):
        assert response.status_code == 422
        assert secret not in response.text and ".py" not in response.text and "/app" not in response.text
