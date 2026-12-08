"""
Database backup & restore management for the Pharmacy POS Administration page.

All endpoints are gated to the `System Manager` role. Destructive operations
(restore, delete, settings writes) require the typed-phrase confirmation
handled by the frontend.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import frappe
from frappe import _
from frappe.utils import get_site_path, now_datetime
from frappe.utils.backups import (
    BACKUP_ENCRYPTION_CONFIG_KEY,
    BackupGenerator,
    get_backup_encryption_key,
    new_backup,
)


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #

ADMIN_ROLES = {"System Manager"}
_TS_RE = re.compile(r"^(\d{8}_\d{6})-")


def _require_admin() -> None:
    roles = set(frappe.get_roles(frappe.session.user))
    if not (ADMIN_ROLES & roles):
        frappe.throw(_("Only System Manager may manage backups."), frappe.PermissionError)


def _backup_dir() -> Path:
    return Path(get_site_path("private", "backups"))


def _bench_dir() -> str:
    # frappe.get_site_path() → sites/<site>  (relative to bench)
    # Bench root is two levels up from the site path.
    return os.path.abspath(os.path.join(get_site_path(), "..", ".."))


def _safe_name(name: str) -> str:
    if not name or "/" in name or "\\" in name or ".." in name:
        frappe.throw(_("Invalid filename."))
    return name


def _safe_timestamp(ts: str) -> str:
    if not ts or not re.fullmatch(r"\d{8}_\d{6}", ts or ""):
        frappe.throw(_("Invalid backup timestamp."))
    return ts


def _as_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def _parse_ts(ts: str) -> str:
    try:
        return datetime.strptime(ts, "%Y%m%d_%H%M%S").isoformat()
    except Exception:
        return ts


def _classify(name: str) -> str:
    if name.endswith("-database.sql.gz") or name.endswith("-database.sql"):
        return "database"
    if name.endswith("-database.sql.gz.enc"):
        return "database_encrypted"
    if name.endswith("-files.tar"):
        return "files"
    if name.endswith("-private-files.tar"):
        return "private_files"
    if name.endswith("-site_config_backup.json"):
        return "config"
    return "other"


# --------------------------------------------------------------------------- #
# Read                                                                        #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def list_backups():
    """Scan the private backups folder and return grouped-by-timestamp entries."""
    _require_admin()
    bdir = _backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)

    groups: dict[str, dict] = {}
    for p in sorted(bdir.iterdir()):
        if not p.is_file():
            continue
        m = _TS_RE.match(p.name)
        if not m:
            continue
        ts = m.group(1)
        g = groups.setdefault(
            ts,
            {
                "timestamp": ts,
                "created_at": _parse_ts(ts),
                "files": {},
                "total_size": 0,
                "encrypted": False,
            },
        )
        kind = _classify(p.name)
        if kind == "database_encrypted":
            g["encrypted"] = True
        stat = p.stat()
        g["files"][kind] = {
            "name": p.name,
            "size": stat.st_size,
            "size_human": _human_size(stat.st_size),
        }
        g["total_size"] += stat.st_size

    out = []
    for ts in sorted(groups.keys(), reverse=True):
        g = groups[ts]
        g["total_size_human"] = _human_size(g["total_size"])
        g["has_db"] = ("database" in g["files"]) or ("database_encrypted" in g["files"])
        g["has_files"] = "files" in g["files"]
        g["has_private_files"] = "private_files" in g["files"]
        out.append(g)

    return {
        "backups": out,
        "settings": _get_settings_dict(),
        "site": frappe.local.site,
        "backup_dir": str(bdir),
    }


@frappe.whitelist()
def get_settings():
    _require_admin()
    return _get_settings_dict()


def _get_settings_dict() -> dict:
    cfg = frappe.get_site_config() or {}
    has_key = bool(cfg.get(BACKUP_ENCRYPTION_CONFIG_KEY))
    return {
        "backup_limit": int(cfg.get("backup_limit", 3) or 3),
        "scheduled_backup_enabled": not bool(cfg.get("disable_scheduled_backup", 0)),
        "encryption_key_configured": has_key,
        "backup_dir": str(_backup_dir()),
        "site": frappe.local.site,
    }


# --------------------------------------------------------------------------- #
# Create                                                                      #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def create_backup(with_files=False, with_private_files=True, encrypt=False):
    """Enqueue a new backup. Returns immediately."""
    _require_admin()
    with_files = _as_bool(with_files)
    with_private_files = _as_bool(with_private_files)
    encrypt = _as_bool(encrypt)

    ignore_files = not (with_files or with_private_files)

    job_tag = now_datetime().strftime("%Y%m%d_%H%M%S")
    frappe.enqueue(
        "pharmacy_pos.pharmacy_pos.api.backups._do_backup",
        queue="long",
        timeout=3600,
        job_name=f"pharma_backup_{job_tag}",
        ignore_files=ignore_files,
        with_files=with_files,
        with_private_files=with_private_files,
        encrypt=encrypt,
        user=frappe.session.user,
    )
    return {
        "status": "queued",
        "message": _("Backup started in the background. Refresh in about a minute."),
    }


def _do_backup(ignore_files=False, with_files=False, with_private_files=False, encrypt=False, user=None):
    """Background job entrypoint."""
    kwargs = dict(
        ignore_files=ignore_files,
        compress=True,
        force=True,
        verbose=False,
    )

    if encrypt:
        # Ensure the site has an encryption key; Frappe generates one if missing.
        get_backup_encryption_key()

    bg: BackupGenerator = new_backup(**kwargs)

    # Mirror partial ignores if the caller only wanted one of the two file trees.
    # new_backup takes a single ignore_files flag, so when someone asked for only
    # private files we remove the public archive after the fact.
    try:
        if not with_files and getattr(bg, "backup_path_files", None):
            p = Path(bg.backup_path_files)
            if p.exists():
                p.unlink()
        if not with_private_files and getattr(bg, "backup_path_private_files", None):
            p = Path(bg.backup_path_private_files)
            if p.exists():
                p.unlink()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Pharmacy backup — partial file cleanup failed")

    if user:
        try:
            frappe.publish_realtime(
                event="pharmacy_backup_done",
                message={"ok": True, "timestamp": now_datetime().isoformat()},
                user=user,
            )
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Delete                                                                      #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def delete_backup(timestamp):
    _require_admin()
    ts = _safe_timestamp(timestamp)
    bdir = _backup_dir()
    removed = []
    for p in bdir.iterdir():
        if p.is_file() and p.name.startswith(ts + "-"):
            p.unlink()
            removed.append(p.name)
    if not removed:
        frappe.throw(_("No files matched that backup."))
    return {"removed": removed, "count": len(removed)}


# --------------------------------------------------------------------------- #
# Download                                                                    #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def download_backup(filename):
    """Stream a single backup file as a download response."""
    _require_admin()
    name = _safe_name(filename)
    path = _backup_dir() / name
    if not path.exists() or not path.is_file():
        frappe.throw(_("Backup file not found."))

    with open(path, "rb") as fh:
        content = fh.read()

    frappe.local.response.filename = name
    frappe.local.response.filecontent = content
    frappe.local.response.type = "download"


# --------------------------------------------------------------------------- #
# Upload                                                                      #
# --------------------------------------------------------------------------- #


_ALLOWED_UPLOAD_SUFFIXES = (
    "-database.sql.gz",
    "-database.sql.gz.enc",
    "-database.sql",
    "-files.tar",
    "-private-files.tar",
    "-site_config_backup.json",
)


@frappe.whitelist()
def upload_backup():
    """Accept a multipart upload and drop it into the backups folder.

    The file must already follow Frappe's naming convention
    (<YYYYMMDD_HHMMSS>-<sitename>-<kind>.<ext>) so it joins an existing
    timestamped group and shows up in the list.
    """
    _require_admin()
    files = frappe.request.files
    if not files or "file" not in files:
        frappe.throw(_("No file uploaded. Attach the backup as the 'file' field."))

    up = files["file"]
    name = _safe_name(os.path.basename(up.filename or ""))

    if not _TS_RE.match(name):
        frappe.throw(_("Filename must start with the timestamp prefix (YYYYMMDD_HHMMSS-...)."))
    if not any(name.endswith(suf) for suf in _ALLOWED_UPLOAD_SUFFIXES):
        frappe.throw(_("Unrecognised backup file extension."))

    bdir = _backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    dest = bdir / name
    with open(dest, "wb") as fh:
        shutil.copyfileobj(up.stream, fh)

    return {"status": "ok", "name": name, "size": dest.stat().st_size}


# --------------------------------------------------------------------------- #
# Restore                                                                     #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def restore_backup(filename, confirm_phrase, with_public_files=False, with_private_files=False):
    """Restore the database from an existing backup file.

    Spawns `bench --site <site> restore <path>` as a detached subprocess.
    The site is briefly unavailable while the restore runs.
    """
    _require_admin()

    expected = f"RESTORE {frappe.local.site}"
    if (confirm_phrase or "").strip() != expected:
        frappe.throw(_("Confirmation mismatch. Type exactly: {0}").format(expected))

    name = _safe_name(filename)
    path = _backup_dir() / name
    if not path.exists():
        frappe.throw(_("Backup file not found."))
    kind = _classify(name)
    if kind not in ("database", "database_encrypted"):
        frappe.throw(_("Pick the SQL dump (database file), not an archive."))

    cfg = frappe.get_site_config() or {}
    db_root_pw = cfg.get("db_root_password") or ""
    if not db_root_pw:
        frappe.throw(
            _("db_root_password is not set in site_config.json; restore cannot run without it.")
        )

    bench_bin = shutil.which("bench") or "bench"
    cmd = [
        bench_bin,
        "--site",
        frappe.local.site,
        "restore",
        str(path),
        "--db-root-password",
        db_root_pw,
        "--yes",
    ]

    # Attach matching archives if the user asked to restore files too.
    ts = name.split("-", 1)[0]
    pub = _backup_dir() / f"{ts}-{frappe.local.site.replace('.', '_')}-files.tar"
    prv = _backup_dir() / f"{ts}-{frappe.local.site.replace('.', '_')}-private-files.tar"
    if _as_bool(with_public_files) and pub.exists():
        cmd += ["--with-public-files", str(pub)]
    if _as_bool(with_private_files) and prv.exists():
        cmd += ["--with-private-files", str(prv)]

    if kind == "database_encrypted":
        key = cfg.get(BACKUP_ENCRYPTION_CONFIG_KEY)
        if not key:
            frappe.throw(
                _(
                    "This backup is encrypted but no backup_encryption_key is configured on the "
                    "destination site. Set it before restoring."
                )
            )
        cmd += ["--encryption-key", key]

    log_dir = Path(get_site_path("logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"restore_{now_datetime().strftime('%Y%m%d_%H%M%S')}.log"

    # Launch detached so this HTTP request can return before the site restarts.
    with open(log_path, "ab", buffering=0) as logfh:
        subprocess.Popen(
            cmd,
            cwd=_bench_dir(),
            stdout=logfh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    return {
        "status": "started",
        "log_path": str(log_path),
        "message": _(
            "Restore kicked off. The site will be briefly unavailable while it runs. "
            "Refresh the page in 1–2 minutes."
        ),
    }


# --------------------------------------------------------------------------- #
# Settings                                                                    #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def update_settings(backup_limit=None, scheduled_backup_enabled=None):
    _require_admin()

    cfg_path = Path(get_site_path("site_config.json"))
    cfg = json.loads(cfg_path.read_text())

    if backup_limit is not None and backup_limit != "":
        try:
            lim = int(backup_limit)
        except (TypeError, ValueError):
            frappe.throw(_("Backup limit must be a whole number."))
        if lim < 1 or lim > 100:
            frappe.throw(_("Backup limit must be between 1 and 100."))
        cfg["backup_limit"] = lim

    if scheduled_backup_enabled is not None:
        cfg["disable_scheduled_backup"] = 0 if _as_bool(scheduled_backup_enabled) else 1

    cfg_path.write_text(json.dumps(cfg, indent=2))
    # Refresh in-memory conf so subsequent reads see the new values.
    frappe.conf.update(cfg)
    return _get_settings_dict()


@frappe.whitelist()
def generate_encryption_key():
    """Generate and persist a backup encryption key if the site doesn't have one."""
    _require_admin()
    key = get_backup_encryption_key()  # Creates and stores if missing.
    return {"encryption_key_configured": True, "key_preview": f"{key[:6]}…{key[-4:]}"}
