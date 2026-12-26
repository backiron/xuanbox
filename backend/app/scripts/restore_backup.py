import base64
import argparse
import json
import shutil
import tarfile
from pathlib import Path

from sqlalchemy import create_engine, text

from app.core.config import settings
from app.services.backup_crypto import ENCRYPTED_SUFFIX, decrypt_file
from app.services.backup_service import BACKUP_STORAGE_DIRS, backup_tables


def normalize_row(row: dict) -> dict:
    normalized = {}
    for key, value in row.items():
        if isinstance(value, dict) and set(value) == {"__bytes__"}:
            normalized[key] = base64.b64decode(value["__bytes__"])
        elif isinstance(value, (dict, list)):
            normalized[key] = json.dumps(value, ensure_ascii=False)
        else:
            normalized[key] = value
    return normalized


def safe_extract(archive: tarfile.TarFile, target: Path) -> None:
    target_root = target.resolve()
    for member in archive.getmembers():
        member_path = (target / member.name).resolve()
        if target_root not in (member_path, *member_path.parents):
            raise SystemExit(f"Unsafe backup archive member: {member.name}")
    archive.extractall(target)


def self_references(table_name: str) -> list[tuple[str, str]]:
    """(column, referenced column) pairs where a table points at its own rows, e.g. folders.parent_id -> folders.id."""
    import app.models  # noqa: F401  registers all models on Base.metadata
    from app.core.database import Base

    table = Base.metadata.tables.get(table_name)
    if table is None:
        return []
    return [(key.parent.name, key.column.name) for key in table.foreign_keys if key.column.table is table]


def parents_first(rows: list[dict], references: list[tuple[str, str]]) -> list[dict]:
    """Order rows so that a row comes after every row of the same table it points at.

    A backup lists rows in the order Postgres happens to return them, which puts an updated parent
    after its children; inserting in that order breaks the table's own foreign key.
    Rows caught in a cycle, or pointing at a row that is not in the backup, keep their place at the end.
    """
    if not references or len(rows) < 2:
        return rows
    ordered: list[dict] = []
    placed: dict[str, set] = {referenced: set() for _, referenced in references}
    present: dict[str, set] = {referenced: {row.get(referenced) for row in rows} for _, referenced in references}
    remaining = rows
    while remaining:
        waiting = []
        for row in remaining:
            ready = all(
                row.get(column) is None or row.get(column) in placed[referenced] or row.get(column) not in present[referenced]
                for column, referenced in references
            )
            if ready:
                ordered.append(row)
                for _, referenced in references:
                    placed[referenced].add(row.get(referenced))
            else:
                waiting.append(row)
        if len(waiting) == len(remaining):
            ordered.extend(waiting)
            break
        remaining = waiting
    return ordered


LINK_TOKEN_PURPOSES = {"shares": "shares.public_token", "transfer_sessions": "transfer_sessions.public_token"}


def from_older_layout(table_name: str, rows: list[dict]) -> list[dict]:
    """Bring rows from a backup made before link tokens were encrypted (schema 0023 and earlier) up to date.

    Such a backup holds share and QR-upload tokens in the clear and has no shares.token_hash.
    """
    purpose = LINK_TOKEN_PURPOSES.get(table_name)
    if purpose is None:
        return rows
    import hashlib

    from app.services.encryption_service import TEXT_PREFIX, decrypt_text, encrypt_text

    for row in rows:
        token = row.get("public_token")
        if token is None:
            continue
        if table_name == "shares" and not row.get("token_hash"):
            row["token_hash"] = hashlib.sha256(decrypt_text(token, purpose).encode("utf-8")).hexdigest()
        if not token.startswith(TEXT_PREFIX):
            row["public_token"] = encrypt_text(token, purpose)
    return rows


def restore_archive(archive_path: Path, *, storage_root: Path, yes: bool) -> None:
    if not yes:
        raise SystemExit("Refusing to restore without --yes")
    if not archive_path.exists():
        raise SystemExit(f"Backup archive not found: {archive_path}")

    extract_root = storage_root / "restore_tmp" / archive_path.stem
    if extract_root.exists():
        shutil.rmtree(extract_root)
    extract_root.mkdir(parents=True, exist_ok=True)

    plain_archive = archive_path
    if archive_path.name.endswith(ENCRYPTED_SUFFIX):
        plain_archive = extract_root.parent / f"{archive_path.stem}.decrypted.tar.gz"
        decrypt_file(archive_path, plain_archive)
    try:
        with tarfile.open(plain_archive, "r:gz") as archive:
            safe_extract(archive, extract_root)
    finally:
        if plain_archive != archive_path:
            plain_archive.unlink(missing_ok=True)

    database_export_path = extract_root / "database_export.json"
    if not database_export_path.exists():
        raise SystemExit("Backup archive is missing database_export.json")
    database_export = json.loads(database_export_path.read_text(encoding="utf-8"))

    # Stored files are swapped in only once the database rows are in, and the database commits only
    # once the swap worked, so a restore that fails half way leaves both as they were.
    staged: list[tuple[Path, Path, Path]] = []
    for dirname in BACKUP_STORAGE_DIRS:
        source = extract_root / dirname
        if not source.exists():
            continue
        target = storage_root / dirname
        incoming = storage_root / f"{dirname}.restore_new"
        previous = storage_root / f"{dirname}.restore_old"
        for leftover in (incoming, previous):
            if leftover.exists():
                shutil.rmtree(leftover)
        shutil.copytree(source, incoming)
        staged.append((target, incoming, previous))

    engine = create_engine(settings.sync_database_url)
    tables = [table for table in backup_tables() if table in database_export]
    swapped: list[tuple[Path, Path, Path]] = []
    try:
        with engine.begin() as connection:
            for table in reversed(tables):
                connection.execute(text(f'DELETE FROM "{table}"'))
            for table in tables:
                rows = [normalize_row(row) for row in database_export.get(table, [])]
                if not rows:
                    continue
                rows = parents_first(from_older_layout(table, rows), self_references(table))
                columns = list(rows[0].keys())
                column_sql = ", ".join(f'"{column}"' for column in columns)
                value_sql = ", ".join(f":{column}" for column in columns)
                statement = text(f'INSERT INTO "{table}" ({column_sql}) VALUES ({value_sql})')
                connection.execute(statement, rows)
            for target, incoming, previous in staged:
                if target.exists():
                    target.rename(previous)
                swapped.append((target, incoming, previous))
                incoming.rename(target)
    except BaseException:
        for target, incoming, previous in reversed(swapped):
            if target.exists() and not incoming.exists():
                target.rename(incoming)
            if previous.exists() and not target.exists():
                previous.rename(target)
        for _, incoming, _ in staged:
            shutil.rmtree(incoming, ignore_errors=True)
        shutil.rmtree(extract_root, ignore_errors=True)
        raise
    for _, _, previous in staged:
        shutil.rmtree(previous, ignore_errors=True)
    shutil.rmtree(extract_root, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Restore a XuanBox backup archive into the configured database and storage root.")
    parser.add_argument("archive", type=Path)
    parser.add_argument("--storage-root", type=Path, default=Path(settings.STORAGE_ROOT))
    parser.add_argument("--yes", action="store_true", help="Confirm that the target database and storage can be overwritten.")
    args = parser.parse_args()
    restore_archive(args.archive, storage_root=args.storage_root, yes=args.yes)


if __name__ == "__main__":
    main()
