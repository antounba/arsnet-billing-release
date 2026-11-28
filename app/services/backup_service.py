"""Safe SQLite backup & restore using the native sqlite3.backup() API + integrity validation."""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import reset_engine
from app.models import User
from app.services.audit_service import audit
from app.utils.timeutil import now


def validate_sqlite_file(path: Path) -> tuple[bool, str]:
    """Run PRAGMA integrity_check on a SQLite database file."""
    if not path.is_file():
        return False, "File backup tidak ditemukan"
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            res = conn.execute("PRAGMA integrity_check").fetchone()
            ok = bool(res and str(res[0]).lower() == "ok")
            return ok, str(res[0]) if res else "integrity_check gagal"
        finally:
            conn.close()
    except Exception as exc:
        return False, f"File SQLite rusak/tidak valid: {exc}"


def _atomic_sqlite_backup(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(src.as_posix())
    dst_conn = sqlite3.connect(dst.as_posix())
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def prune_old_backups() -> int:
    s = get_settings()
    s.ensure_dirs()
    cutoff = now() - timedelta(days=max(1, s.backup_retention_days))
    removed = 0
    for f in sorted(s.backup_dir.glob("arsnet_backup_*.db")):
        mtime = f.stat().st_mtime
        from datetime import datetime

        if datetime.fromtimestamp(mtime) < cutoff:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def create_backup(db: Session | None = None, user: User | None = None, prefix: str = "arsnet_backup") -> dict[str, Any]:
    s = get_settings()
    s.ensure_dirs()
    ts = now()
    fname = f"{prefix}_{ts.strftime('%Y%m%d_%H%M%S')}.db"
    dst = s.backup_dir / fname
    _atomic_sqlite_backup(s.database_path, dst)
    ok, msg = validate_sqlite_file(dst)
    if not ok:
        dst.unlink(missing_ok=True)
        raise RuntimeError(f"Validasi integritas backup gagal: {msg}")
    pruned = prune_old_backups()
    size_kb = round(dst.stat().st_size / 1024, 1)
    if db is not None:
        audit(db, "backup.create", f"Backup SQLite dibuat: {fname} ({size_kb} KB)", user=user, commit=True)
    return {"filename": fname, "path": str(dst), "size_kb": size_kb, "integrity": msg, "pruned": pruned}


def list_backups() -> list[dict[str, Any]]:
    s = get_settings()
    s.ensure_dirs()
    out: list[dict[str, Any]] = []
    for f in sorted(s.backup_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = f.stat()
        from datetime import datetime

        out.append(
            {
                "filename": f.name,
                "size_kb": round(st.st_size / 1024, 1),
                "modified_at": datetime.fromtimestamp(st.st_mtime),
            }
        )
    return out


def resolve_backup_path(filename: str) -> Path | None:
    s = get_settings()
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name.endswith(".db"):
        return None
    p = (s.backup_dir / safe_name).resolve()
    if p.parent != s.backup_dir.resolve() or not p.is_file():
        return None
    return p


def restore_backup(filename: str, user: User | None = None) -> tuple[bool, str]:
    s = get_settings()
    src = resolve_backup_path(filename)
    if src is None:
        return False, "File backup tidak ditemukan"
    ok, msg = validate_sqlite_file(src)
    if not ok:
        return False, f"Restore dibatalkan — file backup tidak valid: {msg}"

    # Safety snapshot before overwriting live DB
    if s.database_path.is_file():
        pre = s.backup_dir / f"pre_restore_{now().strftime('%Y%m%d_%H%M%S')}.db"
        _atomic_sqlite_backup(s.database_path, pre)

    _atomic_sqlite_backup(src, s.database_path)
    reset_engine()
    return True, f"Database berhasil dipulihkan dari {src.name}"
