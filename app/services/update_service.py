"""Hidden GitHub repository update checker and safe updater.

Repository URL and GitHub token are read strictly from environment variables (.env)
and are NEVER returned to the UI, templates, or logs.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import BASE_DIR, get_settings
from app.models import User
from app.services import backup_service
from app.services.audit_service import audit


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "safe.directory=*", *args],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_git_env(),
    )


def _read_version_file() -> str:
    vf = BASE_DIR / "VERSION"
    if vf.is_file():
        return vf.read_text(encoding="utf-8").strip() or "1.0.0"
    return "1.0.0"


def _local_git_commit() -> str | None:
    try:
        res = _run_git(["rev-parse", "--short", "HEAD"], timeout=5)
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return None


def get_update_status_summary() -> dict[str, Any]:
    s = get_settings()
    return {
        "version": _read_version_file(),
        "local_commit": _local_git_commit() or "-",
        "configured": bool(s.update_github_repo),
        "branch": s.update_github_branch,
    }


def check_for_updates() -> dict[str, Any]:
    """Check GitHub API for newer commits without exposing repository URL or token."""
    s = get_settings()
    base = get_update_status_summary()
    if not s.update_github_repo:
        return {
            **base,
            "checked": False,
            "update_available": False,
            "message": "Server update belum dikonfigurasi oleh administrator sistem (.env).",
        }

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "SmartBilling-Updater"}
    if s.update_github_token:
        headers["Authorization"] = f"Bearer {s.update_github_token}"

    api_url = f"https://api.github.com/repos/{s.update_github_repo}/commits/{s.update_github_branch}"
    try:
        resp = httpx.get(api_url, headers=headers, timeout=15)
        if resp.status_code >= 400:
            return {
                **base,
                "checked": False,
                "update_available": False,
                "message": f"Gagal memeriksa pembaruan (HTTP {resp.status_code}). Periksa konfigurasi token/branch.",
            }
        data = resp.json()
        remote_sha = str(data.get("sha") or "")[:7]
        commit_info = data.get("commit") or {}
        remote_msg = str(commit_info.get("message") or "").splitlines()[0][:120]
        remote_date = str((commit_info.get("committer") or {}).get("date") or "")[:19].replace("T", " ")
        local_sha = base["local_commit"]
        available = bool(remote_sha and remote_sha != local_sha)
        return {
            **base,
            "checked": True,
            "update_available": available,
            "remote_commit": remote_sha,
            "remote_date": remote_date,
            "remote_message": remote_msg,
            "message": (
                f"Tersedia versi baru ({remote_sha}: {remote_msg})"
                if available
                else "Aplikasi sudah menggunakan versi terbaru."
            ),
        }
    except Exception:
        return {
            **base,
            "checked": False,
            "update_available": False,
            "message": "Tidak dapat menghubungi server pembaruan. Periksa koneksi internet server.",
        }


def apply_update(db: Session, user: User | None = None) -> tuple[bool, str]:
    """Create safety SQLite backup, pull latest code from hidden GitHub repo, and run DB migrations."""
    s = get_settings()
    if not s.update_github_repo:
        return False, "Server update belum dikonfigurasi di .env."
    if not (BASE_DIR / ".git").exists():
        return False, "Direktori aplikasi bukan git repository. Clone dari repositori terlebih dahulu."

    # 1. Mandatory safety backup before touching code
    binfo = backup_service.create_backup(db, user=user, prefix="pre_update")

    # 2. Construct authenticated URL strictly in-memory (never logged or saved in .git/config)
    if s.update_github_token:
        remote_url = f"https://x-access-token:{s.update_github_token}@github.com/{s.update_github_repo}.git"
    else:
        remote_url = f"https://github.com/{s.update_github_repo}.git"

    try:
        # Fetch then hard-reset tracked code files (preserves .env, data/*.db, backups/, logs/, .venv/)
        fetch_res = _run_git(["fetch", "--depth", "1", remote_url, s.update_github_branch], timeout=120)
        if fetch_res.returncode != 0:
            return False, "Gagal mengunduh pembaruan dari server (periksa koneksi internet / konfigurasi branch)."

        reset_res = _run_git(["reset", "--hard", "FETCH_HEAD"], timeout=60)
        if reset_res.returncode != 0:
            return False, "Update gagal saat menerapkan file baru."

        # 3. Install any new Python dependencies safely
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )

        # 4. Run additive DB migrations + RBAC seed using the freshly updated code
        subprocess.run(
            [sys.executable, "-m", "app.cli", "init-db"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=60,
        )
        audit(
            db,
            "system.update",
            f"Update aplikasi selesai (backup: {binfo['filename']}, commit: {_local_git_commit() or '-'})",
            user=user,
            commit=True,
        )
        return True, f"Update berhasil! Backup tersimpan ({binfo['filename']}). Silakan restart service/uvicorn."
    except Exception:
        return False, "Terjadi kendala saat menjalankan proses update."
