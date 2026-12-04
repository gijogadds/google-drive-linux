"""
Google Drive for Linux - Configuration & Environment Manager
"""
import os
import copy
import json
import shutil
import subprocess
import threading
import urllib.parse
from pathlib import Path
from typing import Dict, Any, Optional, List

_CONFIG_WRITE_LOCK = threading.Lock()


def _atomic_write_text(path: str, content: str, mode: Optional[int] = None):
    """Write text atomically via sibling temp file + fsync + os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise

APP_NAME = "google-drive-linux"
DEFAULT_MOUNT_POINT = os.path.expanduser("~/GoogleDrive")
CONFIG_DIR = os.path.expanduser(f"~/.config/{APP_NAME}")
CACHE_DIR = os.path.expanduser(f"~/.cache/{APP_NAME}")
METADATA_DB_PATH = os.path.join(CONFIG_DIR, "metadata.db")
CONFIG_FILE_PATH = os.path.join(CONFIG_DIR, "config.json")
ACCOUNTS_FILE_PATH = os.path.join(CONFIG_DIR, "accounts.json")
LOG_DIR = os.path.join(CONFIG_DIR, "logs")
IPC_SOCKET_PATH = os.path.join(CONFIG_DIR, "gdrive_ipc.sock")
MCP_SOCKET_PATH = os.path.join(CONFIG_DIR, "dfd_mcp.sock")

# Google Drive Client OAuth Credentials (installed desktop app default)
# Supports custom overrides via environment variables or config.json
DEFAULT_CLIENT_ID = os.environ.get(
    "GDRIVE_CLIENT_ID",
    "202264815644.apps.googleusercontent.com"
)
DEFAULT_CLIENT_SECRET = os.environ.get(
    "GDRIVE_CLIENT_SECRET",
    "X4Z3ca8xfWDb1Voo-F9a7ZxJ"
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "mount_point": DEFAULT_MOUNT_POINT,
    "cache_dir": CACHE_DIR,
    "sync_mode": "stream",  # 'stream' (on-demand) or 'mirror' (offline sync)
    "max_cache_size_gb": 10,
    "chunk_size_mb": 16,
    "upload_bandwidth_kbps": 0,    # 0 = unlimited
    "download_bandwidth_kbps": 0,  # 0 = unlimited
    "auto_update": True,
    "update_check_interval_hours": 12,
    "enable_nautilus_integration": True,
    "enable_mcp_server": True,
    "start_at_login": True,
    "notifications_enabled": True,
    "docs_engine": "native",
    "docs_export_mode": "LINK",            # 'LINK' | 'OPEN_DOCUMENT' | 'MS_OFFICE'
    "missing_file_behavior": "UNSYNC",     # 'UNSYNC' (safe default) | 'DELETE'
    "max_sync_workers": 4,                 # Bounded parallel transfers per account (1-12)
    "conflict_policies": {
        "LOCAL_EDIT_CLOUD_EDIT": "KEEP_BOTH",
        "LOCAL_EDIT_CLOUD_DELETE": "KEEP_LOCAL",
        "LOCAL_EDIT_UNSYNC": "KEEP_LOCAL",
        "LOCAL_DELETE_CLOUD_EDIT": "KEEP_CLOUD",
    },
    "proxy_config": {
        "mode": "SYSTEM",                  # 'NONE' | 'SYSTEM' | 'MANUAL'
        "type": "HTTP",
        "host": None,
        "port": None,
        "username": None,
        "password": None,
    },
}


def ensure_nautilus_mount_icons(config: Dict[str, Any]) -> bool:
    """Install the Google Drive logo icon for Nautilus sidebar mounts and configure x-gvfs mount icon options."""
    import shutil
    import urllib.parse

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    logo_svg = os.path.join(project_root, "assets", "icons", "drive_logo_24px.svg")
    logo_png = os.path.join(project_root, "assets", "icons", "drive_fs.png")

    # 1. Install google-drive and google-drive-symbolic into user icon themes so GTK4/Nautilus renders the colorful Drive logo
    for theme_name in ("hicolor", "Yaru", "Yaru-dark", "Adwaita"):
        for sub in ("scalable/apps", "scalable/devices", "symbolic/apps", "symbolic/devices"):
            dest_dir = os.path.expanduser(f"~/.local/share/icons/{theme_name}/{sub}")
            try:
                os.makedirs(dest_dir, exist_ok=True)
                if os.path.exists(logo_svg):
                    shutil.copy2(logo_svg, os.path.join(dest_dir, "google-drive.svg"))
                    shutil.copy2(logo_svg, os.path.join(dest_dir, "google-drive-symbolic.svg"))
            except Exception:
                pass
        if os.path.exists(logo_png):
            png_dir = os.path.expanduser(f"~/.local/share/icons/{theme_name}/256x256/apps")
            try:
                os.makedirs(png_dir, exist_ok=True)
                shutil.copy2(logo_png, os.path.join(png_dir, "google-drive.png"))
                shutil.copy2(logo_png, os.path.join(png_dir, "google-drive-symbolic.png"))
            except Exception:
                pass

    # 2. Ensure /etc/fstab has noauto,user,x-gvfs-show,x-gvfs-icon=google-drive,x-gvfs-symbolic-icon=google-drive-symbolic
    #    for each configured account mount point so gvfs-udisks2-volume-monitor gives Nautilus the Google Drive logo!
    mounts = dict(config.get("account_mounts") or {})
    primary_mp = config.get("mount_point") or DEFAULT_MOUNT_POINT
    if primary_mp and primary_mp not in mounts.values():
        mounts["primary"] = primary_mp

    names = dict(config.get("account_names") or {})
    desired_lines = []
    for acc_id, mp in mounts.items():
        if not mp:
            continue
        mp_clean = mp.rstrip("/")
        escaped_mp = mp_clean.replace(" ", "\\040")
        display_name = names.get(acc_id) or os.path.basename(mp_clean) or "Google Drive"
        encoded_name = urllib.parse.quote(display_name, safe="")
        opts = (
            f"noauto,user,x-gvfs-show,x-gvfs-name={encoded_name},"
            f"x-gvfs-icon=google-drive,x-gvfs-symbolic-icon=google-drive-symbolic"
        )
        desired_lines.append(f"GoogleDriveFUSE {escaped_mp} fuse.GoogleDriveFUSE {opts} 0 0 # google-drive-linux")

    fstab_path = "/etc/fstab"
    if not os.path.exists(fstab_path):
        return True

    try:
        with open(fstab_path, "r", encoding="utf-8") as f:
            existing_content = f.read()
        existing_lines = [ln for ln in existing_content.splitlines() if "# google-drive-linux" not in ln and "fuse.GoogleDriveFUSE" not in ln]
        current_gdf_lines = [ln.strip() for ln in existing_content.splitlines() if "# google-drive-linux" in ln]
        if sorted(current_gdf_lines) == sorted(desired_lines):
            return True

        new_content = "\n".join(existing_lines).rstrip() + "\n"
        if desired_lines:
            new_content += "\n".join(desired_lines) + "\n"

        tmp_fstab = os.path.join(CACHE_DIR, f"fstab.gdrive.{os.getpid()}.tmp")
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(tmp_fstab, "w", encoding="utf-8") as f:
            f.write(new_content)

        res_ok = False
        try:
            if os.geteuid() == 0:
                stage = "/etc/fstab.gdrive.tmp"
                shutil.copy2(tmp_fstab, stage)
                os.chmod(stage, 0o644)
                os.replace(stage, fstab_path)
                res_ok = True
            elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
                res = subprocess.run(
                    ["pkexec", "sh", "-c", 'cp "$1" /etc/fstab.gdrive.tmp && chmod 644 /etc/fstab.gdrive.tmp && mv /etc/fstab.gdrive.tmp /etc/fstab', "_", tmp_fstab],
                    capture_output=True,
                )
                res_ok = (res.returncode == 0)
        finally:
            try:
                if os.path.exists(tmp_fstab):
                    os.unlink(tmp_fstab)
            except OSError:
                pass
    except Exception as e:
        print(f"[Config] Aviso ao atualizar ícones do Nautilus em /etc/fstab: {e}")
        res_ok = False

    sync_gtk_bookmarks(config)
    update_workspace_desktop_entries(config)
    return res_ok


def ensure_apparmor_allows_mount(mount_point: str) -> bool:
    """Ensure Ubuntu 24.04/26.04+ AppArmor fusermount3 profile allows FUSE mounts under /run/media/."""
    if not mount_point or not mount_point.startswith("/run/media/"):
        return True
    apparmor_profile = "/etc/apparmor.d/fusermount3"
    local_override = "/etc/apparmor.d/local/fusermount3"
    if not os.path.exists(apparmor_profile):
        return True
    try:
        if os.path.exists(local_override):
            with open(local_override, "r", encoding="utf-8") as f:
                if "/run/media/**/" in f.read():
                    return True
    except Exception:
        pass

    rule_cmd = (
        "mkdir -p /etc/apparmor.d/local && "
        "printf '\\nmount fstype=@{fuse_types} options=(nosuid,nodev) options in (ro,rw,noatime,dirsync,nodiratime,noexec,sync) -> /run/media/**/,\n"
        "umount /run/media/**/,\n' >> /etc/apparmor.d/local/fusermount3 && "
        "apparmor_parser -r /etc/apparmor.d/fusermount3"
    )
    try:
        if os.geteuid() == 0:
            res = subprocess.run(["sh", "-c", rule_cmd], capture_output=True)
            return res.returncode == 0
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            res = subprocess.run(["pkexec", "sh", "-c", rule_cmd], capture_output=True)
            return res.returncode == 0
    except Exception:
        pass
    return False


def _run_fusermount_unmount(target: str):
    """Safely invoke fusermount3 or fusermount (guarding against missing binaries)."""
    if not target:
        return
    for bin_name in ("fusermount3", "fusermount"):
        exe = shutil.which(bin_name)
        if exe:
            try:
                subprocess.run([exe, "-uz", target], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=False, timeout=5)
            except Exception:
                pass


def unmount_fuse_path(path: str, remove_if_empty: bool = False):
    """Safely unmount a FUSE mountpoint (including symlinked AppArmor fallback) and optionally remove it if empty."""
    if not path:
        return
    link_target = None
    if os.path.islink(path):
        try:
            link_target = os.readlink(path)
        except OSError:
            link_target = None

    _run_fusermount_unmount(path)
    if link_target:
        _run_fusermount_unmount(link_target)
        fallback_mount = os.path.expanduser("~/.cache/google-drive-linux/fuse_mnt")
        if link_target != fallback_mount:
            _run_fusermount_unmount(fallback_mount)
        if remove_if_empty:
            try:
                os.unlink(path)
            except OSError:
                pass
        return
    if remove_if_empty and os.path.isdir(path) and not os.path.ismount(path):
        try:
            if not os.listdir(path):
                os.rmdir(path)
        except OSError:
            pass


def get_all_configured_mount_points() -> List[str]:
    """Side-effect-free list of all configured FUSE mount points (for systemd ExecStartPre/ExecStopPost)."""
    raw = _read_raw_config()
    mounts: List[str] = []
    seen = set()
    candidates = [raw.get("mount_point"), DEFAULT_MOUNT_POINT]
    acc_mounts = raw.get("account_mounts")
    if isinstance(acc_mounts, dict):
        candidates.extend(acc_mounts.values())
    for mp in candidates:
        if isinstance(mp, str) and mp.strip():
            clean = os.path.expanduser(mp.strip())
            if clean not in seen:
                seen.add(clean)
                mounts.append(clean)
    return mounts


def _read_raw_config() -> Dict[str, Any]:
    if os.path.exists(CONFIG_FILE_PATH):
        try:
            with open(CONFIG_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def _get_fstab_uuid_mounts() -> Dict[str, str]:
    """Parse /etc/fstab to find persistent mount points configured by UUID= or LABEL=."""
    uuid_map: Dict[str, str] = {}
    fstab_path = "/etc/fstab"
    if not os.path.exists(fstab_path):
        return uuid_map
    try:
        with open(fstab_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "fuse.GoogleDriveFUSE" in line:
                    continue
                parts = line.split()
                if len(parts) >= 2:
                    spec, mp = parts[0], parts[1].replace("\\040", " ").rstrip("/")
                    if mp in ("", "/", "/boot", "/boot/efi", "none", "swap"):
                        continue
                    if spec.startswith("UUID="):
                        uuid_val = spec.split("=", 1)[1].strip('"').strip("'")
                        uuid_map[f"UUID:{uuid_val}"] = mp
                    elif spec.startswith("/dev/disk/by-uuid/"):
                        uuid_val = os.path.basename(spec)
                        uuid_map[f"UUID:{uuid_val}"] = mp
                    elif spec.startswith("LABEL="):
                        lbl_val = spec.split("=", 1)[1].strip('"').strip("'")
                        uuid_map[f"LABEL:{lbl_val}"] = mp
    except Exception:
        pass
    return uuid_map


def _get_external_block_devices() -> list:
    """Return list of non-system block devices with their uuid, label, mountpoints, and preferred mountpoint."""
    devices = []
    fstab_map = _get_fstab_uuid_mounts()
    try:
        res = subprocess.run(
            ["lsblk", "-J", "-o", "NAME,UUID,LABEL,MOUNTPOINTS"],
            capture_output=True,
            text=True,
            timeout=4
        )
        if res.returncode != 0 or not res.stdout:
            return devices
        data = json.loads(res.stdout)
    except Exception:
        return devices

    def _walk(nodes):
        for node in nodes or []:
            uuid_val = node.get("uuid")
            label_val = node.get("label")
            raw_mps = [m for m in (node.get("mountpoints") or []) if m]
            # Filter out system root/boot/snap mounts
            valid_mps = [
                m.rstrip("/") for m in raw_mps
                if m not in ("/", "/boot", "/boot/efi", "[SWAP]")
                and not m.startswith("/snap/")
            ]
            if (uuid_val or label_val) and (valid_mps or f"UUID:{uuid_val}" in fstab_map or f"LABEL:{label_val}" in fstab_map):
                fstab_mp = fstab_map.get(f"UUID:{uuid_val}") or fstab_map.get(f"LABEL:{label_val}")
                preferred_mp = None
                if fstab_mp and fstab_mp in valid_mps:
                    preferred_mp = fstab_mp
                elif valid_mps:
                    # Prefer fixed mounts (/mnt/..., /media/...) over temporary udisks (/run/media/...)
                    non_run_mps = [m for m in valid_mps if not m.startswith("/run/media/")]
                    preferred_mp = non_run_mps[0] if non_run_mps else valid_mps[0]

                devices.append({
                    "uuid": uuid_val or "",
                    "label": label_val or "",
                    "mountpoints": valid_mps,
                    "fstab_mp": fstab_mp or "",
                    "preferred_mp": preferred_mp or "",
                })
            if node.get("children"):
                _walk(node["children"])

    _walk(data.get("blockdevices", []))
    return devices


def _resolve_single_mount_path(path: str, meta: dict, devices: list) -> tuple:
    """
    Given a configured mount path and optional saved disk metadata, detect if it resides on an
    external/secondary disk and return (resolved_path, updated_meta, changed).
    """
    if not path:
        return path, meta, False

    clean_path = path.rstrip("/")
    matched_dev = None
    rel_path = ""

    # 1. Try matching by saved UUID or Label first
    if isinstance(meta, dict) and (meta.get("uuid") or meta.get("label")) and meta.get("rel_path") is not None:
        saved_uuid = meta.get("uuid", "")
        saved_label = meta.get("label", "")
        for dev in devices:
            if (saved_uuid and dev["uuid"] == saved_uuid) or (saved_label and dev["label"] == saved_label):
                matched_dev = dev
                rel_path = meta["rel_path"]
                break

    # 2. Try matching against any active mountpoint of any external device
    if matched_dev is None:
        for dev in devices:
            for mp in sorted(dev["mountpoints"], key=len, reverse=True):
                if clean_path == mp:
                    matched_dev = dev
                    rel_path = ""
                    break
                if clean_path.startswith(mp + "/"):
                    matched_dev = dev
                    rel_path = clean_path[len(mp) + 1:]
                    break
            if matched_dev:
                break

    # 3. Try matching legacy /run/media/<user>/<label>/<rel_path> or /media/<user>/<label>/<rel_path>
    #    even after reboot when /run/media/<user>/<label> no longer exists
    if matched_dev is None:
        parts = clean_path.split("/")
        # e.g. ['', 'run', 'media', 'gadds', 'Seagate Backup Plus Drive', 'Giovanni Augusto']
        if len(parts) >= 5 and parts[1] == "run" and parts[2] == "media":
            candidate_label = parts[4]
            candidate_rel = "/".join(parts[5:])
            for dev in devices:
                if dev["label"] and dev["label"] == candidate_label:
                    matched_dev = dev
                    rel_path = candidate_rel
                    break
        elif len(parts) >= 4 and parts[1] == "media":
            candidate_label = parts[3]
            candidate_rel = "/".join(parts[4:])
            for dev in devices:
                if dev["label"] and dev["label"] == candidate_label:
                    matched_dev = dev
                    rel_path = candidate_rel
                    break

    if matched_dev is None:
        return clean_path, meta, False

    new_meta = {
        "uuid": matched_dev["uuid"],
        "label": matched_dev["label"],
        "rel_path": rel_path,
    }
    preferred_mp = matched_dev.get("preferred_mp")
    if not preferred_mp:
        return clean_path, new_meta, (new_meta != meta)

    new_path = os.path.join(preferred_mp, rel_path) if rel_path else preferred_mp
    changed = (new_path != clean_path) or (new_meta != meta)
    return new_path, new_meta, changed


def reconcile_external_disk_mounts(config: Dict[str, Any], persist: bool = True) -> bool:
    """
    Automatically detect when an external HD / partition containing Google Drive folders
    was moved or fixed in /etc/fstab (e.g. from /run/media/<user>/<Label> to /mnt/<name>)
    and update config paths + cleanup old FUSE mounts seamlessly.
    Returns True if any mount path or disk metadata was updated.
    """
    devices = _get_external_block_devices()
    if not devices:
        return False

    any_changed = False
    path_migrations = []

    if "account_mount_disks" not in config or not isinstance(config.get("account_mount_disks"), dict):
        config["account_mount_disks"] = {}
    disk_metas = config["account_mount_disks"]

    # 1. Reconcile per-account mount points
    account_mounts = config.get("account_mounts")
    if isinstance(account_mounts, dict):
        for acc_id, mp in list(account_mounts.items()):
            old_meta = disk_metas.get(acc_id)
            new_mp, new_meta, changed = _resolve_single_mount_path(mp, old_meta, devices)
            if new_meta:
                disk_metas[acc_id] = new_meta
            if changed:
                any_changed = True
                if new_mp != mp:
                    path_migrations.append((mp, new_mp))
                    account_mounts[acc_id] = new_mp
                    print(f"[Config] Disco externo reconhecido automaticamente ({new_meta.get('label') or new_meta.get('uuid')}): '{mp}' -> '{new_mp}'")

    # 2. Reconcile primary mount_point
    primary_mp = config.get("mount_point")
    if primary_mp:
        old_p_meta = disk_metas.get("primary")
        new_p_mp, new_p_meta, p_changed = _resolve_single_mount_path(primary_mp, old_p_meta, devices)
        if new_p_meta:
            disk_metas["primary"] = new_p_meta
        if p_changed:
            any_changed = True
            if new_p_mp != primary_mp:
                path_migrations.append((primary_mp, new_p_mp))
                config["mount_point"] = new_p_mp

    # 3. Clean up old FUSE mounts if paths migrated
    for old_path, new_path in set(path_migrations):
        unmount_fuse_path(old_path, remove_if_empty=True)
        try:
            os.makedirs(new_path, exist_ok=True)
        except Exception:
            pass

    if any_changed and persist:
        try:
            with _CONFIG_WRITE_LOCK:
                _atomic_write_text(CONFIG_FILE_PATH, json.dumps(config, indent=2))
            ensure_nautilus_mount_icons(config)
        except Exception as e:
            print(f"[Config] Erro ao salvar migração automática de disco: {e}")

    return any_changed


def ensure_directories():
    """Ensure all required application directories exist, recovering from stale FUSE mounts if needed."""
    raw = _read_raw_config()
    if raw:
        reconcile_external_disk_mounts(raw, persist=True)
    active_mount = raw.get("mount_point") or DEFAULT_MOUNT_POINT
    active_cache = raw.get("cache_dir") or CACHE_DIR

    # If user configured a custom mount point different from DEFAULT_MOUNT_POINT,
    # clean up DEFAULT_MOUNT_POINT if it is a leftover or stale ENOTCONN mount.
    if active_mount != DEFAULT_MOUNT_POINT:
        try:
            needs_clean = os.path.lexists(DEFAULT_MOUNT_POINT)
        except OSError:
            needs_clean = True
        if needs_clean:
            unmount_fuse_path(DEFAULT_MOUNT_POINT, remove_if_empty=True)

    for path in [CONFIG_DIR, active_cache, LOG_DIR, active_mount]:
        if os.path.islink(path):
            continue
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except OSError:
            # Recover if path is a disconnected FUSE mount (ENOTCONN / FileExistsError)
            unmount_fuse_path(path, remove_if_empty=False)
            try:
                if not os.path.islink(path):
                    Path(path).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    # Ensure Google Drive, Google Docs, Google Sheets, and Google Slides desktop apps, icons, and MIME associations are installed
    ensure_workspace_apps_installed()


def sync_gtk_bookmarks(config: Optional[Dict[str, Any]] = None) -> bool:
    """
    Ensure GTK / Nautilus bookmarks (~/.config/gtk-3.0/bookmarks) contain
    all configured Google Drive account folders with clean labels.
    This guarantees they show in Nautilus left sidebar and in every file dialog
    ('Salvar como...', 'Upload de arquivo', 'Abrir arquivo...').
    """
    if config is None:
        try:
            config = _read_raw_config()
        except Exception:
            config = {}

    bookmarks_file = os.path.expanduser("~/.config/gtk-3.0/bookmarks")
    os.makedirs(os.path.dirname(bookmarks_file), exist_ok=True)

    mounts = dict(config.get("account_mounts") or {})
    primary_mp = config.get("mount_point")
    if primary_mp and primary_mp not in mounts.values():
        mounts["primary"] = primary_mp

    names = dict(config.get("account_names") or {})

    accounts_info = {}
    if os.path.exists(ACCOUNTS_FILE_PATH):
        try:
            with open(ACCOUNTS_FILE_PATH, "r", encoding="utf-8") as f:
                accounts_info = json.load(f)
        except Exception:
            pass

    existing_lines = []
    if os.path.exists(bookmarks_file):
        try:
            with open(bookmarks_file, "r", encoding="utf-8") as f:
                existing_lines = [ln.strip() for ln in f if ln.strip()]
        except Exception:
            existing_lines = []

    our_uris = set()
    for acc_id, mp in mounts.items():
        if mp:
            clean_mp = os.path.abspath(mp).rstrip("/")
            our_uris.add("file://" + urllib.parse.quote(clean_mp))

    filtered_lines = []
    for line in existing_lines:
        parts = line.split(maxsplit=1)
        uri = parts[0]
        label = parts[1] if len(parts) > 1 else ""
        if uri in our_uris:
            continue
        if "GoogleDrive" in label or "Google Drive" in label:
            continue
        filtered_lines.append(line)

    # If the mounts are already exposed in Nautilus and GTK file choosers via /etc/fstab and GVFS
    # (with x-gvfs-show and the official Google Drive logo), we DO NOT add duplicate entries in GTK bookmarks.
    # Instead, we keep GTK bookmarks clean and only remove any leftover Google Drive bookmark entries!
    has_gvfs = False
    if os.path.exists("/etc/fstab"):
        try:
            with open("/etc/fstab", "r", encoding="utf-8") as f:
                fcontent = f.read()
                has_gvfs = "# google-drive-linux" in fcontent and "x-gvfs-show" in fcontent
        except Exception:
            pass

    new_entries = []
    if not has_gvfs:
        is_multi = len([m for m in mounts.values() if m]) > 1
        for acc_id, mp in mounts.items():
            if not mp:
                continue
            clean_mp = os.path.abspath(mp).rstrip("/")
            uri = "file://" + urllib.parse.quote(clean_mp)

            display = names.get(acc_id)
            if not display and acc_id in accounts_info:
                display = accounts_info[acc_id].get("display_name") or accounts_info[acc_id].get("email")
            if not display:
                display = os.path.basename(clean_mp)

            if is_multi:
                label = f"Google Drive ({display})"
            else:
                label = f"Google Drive ({display})" if display and display != "GoogleDrive" else "Google Drive"

            new_entries.append(f"{uri} {label}")

    final_lines = filtered_lines + new_entries
    try:
        _atomic_write_text(bookmarks_file, "\n".join(final_lines) + ("\n" if final_lines else ""))
        return True
    except Exception as e:
        print(f"[Config] Aviso ao atualizar favoritos do GTK: {e}")
        return False


def update_workspace_desktop_entries(config: Optional[Dict[str, Any]] = None) -> bool:
    """
    Generate and install personalized .desktop launchers in ~/.local/share/applications/
    with Desktop Actions for each authenticated Google account.
    """
    if config is None:
        try:
            config = _read_raw_config()
        except Exception:
            config = {}

    accounts_info = {}
    if os.path.exists(ACCOUNTS_FILE_PATH):
        try:
            with open(ACCOUNTS_FILE_PATH, "r", encoding="utf-8") as f:
                accounts_info = json.load(f)
        except Exception:
            pass

    account_names = dict(config.get("account_names") or {})
    account_mounts = dict(config.get("account_mounts") or {})
    user_apps_dir = os.path.expanduser("~/.local/share/applications")
    os.makedirs(user_apps_dir, exist_ok=True)

    launchers = {
        "google-sheets.desktop": {
            "name": "Google Sheets",
            "generic": "Planilhas",
            "comment": "Crie e edite planilhas do Google Sheets em janela de aplicativo independente",
            "exec": "/usr/local/bin/gdrive-doc-launcher --type=sheet %f",
            "icon": "google-sheets",
            "categories": "Office;Spreadsheet;",
            "mimetype": "application/vnd.google-apps.spreadsheet;application/x-google-sheets;",
            "wmclass": "google-sheets",
            "keywords": "Google;Sheets;Planilhas;Excel;Tabela;Drive;",
            "doc_type": "sheet",
            "new_label": "Nova Planilha em Branco",
            "new_flag": "--new-sheet",
        },
        "google-docs.desktop": {
            "name": "Google Docs",
            "generic": "Editor de Textos",
            "comment": "Crie e edite documentos do Google Docs em janela de aplicativo independente",
            "exec": "/usr/local/bin/gdrive-doc-launcher --type=doc %f",
            "icon": "google-docs",
            "categories": "Office;WordProcessor;",
            "mimetype": "application/vnd.google-apps.document;application/x-google-docs;",
            "wmclass": "google-docs",
            "keywords": "Google;Docs;Documentos;Word;Texto;Drive;",
            "doc_type": "doc",
            "new_label": "Novo Documento em Branco",
            "new_flag": "--new-doc",
        },
        "google-slides.desktop": {
            "name": "Google Slides",
            "generic": "Apresentações",
            "comment": "Crie e edite apresentações do Google Slides em janela de aplicativo independente",
            "exec": "/usr/local/bin/gdrive-doc-launcher --type=slide %f",
            "icon": "google-slides",
            "categories": "Office;Presentation;",
            "mimetype": "application/vnd.google-apps.presentation;application/x-google-slides;",
            "wmclass": "google-slides",
            "keywords": "Google;Slides;Apresentações;PowerPoint;Drive;",
            "doc_type": "slide",
            "new_label": "Nova Apresentação em Branco",
            "new_flag": "--new-slide",
        },
    }

    updated_any = False
    for filename, meta in launchers.items():
        doc_type = meta["doc_type"]
        actions = ["NewItem"]
        action_blocks = [
            f"[Desktop Action NewItem]\n"
            f"Name={meta['new_label']}\n"
            f"Exec=/usr/local/bin/gdrive-doc-launcher {meta['new_flag']}"
        ]

        if len(accounts_info) > 1:
            for acc_id, acc_data in accounts_info.items():
                disp = account_names.get(acc_id) or acc_data.get("display_name") or acc_data.get("email") or acc_id
                action_id = f"Acc_{acc_id}"
                actions.append(action_id)
                action_blocks.append(
                    f"[Desktop Action {action_id}]\n"
                    f"Name=Abrir com {disp}\n"
                    f"Exec=/usr/local/bin/gdrive-doc-launcher --type={doc_type} --account={acc_id}"
                )

        actions_str = ";".join(actions) + ";"
        content = (
            f"[Desktop Entry]\n"
            f"Version=1.0\n"
            f"Name={meta['name']}\n"
            f"GenericName={meta['generic']}\n"
            f"Comment={meta['comment']}\n"
            f"Exec={meta['exec']}\n"
            f"Icon={meta['icon']}\n"
            f"Terminal=false\n"
            f"Type=Application\n"
            f"Categories={meta['categories']}\n"
            f"MimeType={meta['mimetype']}\n"
            f"StartupNotify=true\n"
            f"StartupWMClass={meta['wmclass']}\n"
            f"Keywords={meta['keywords']}\n"
            f"Actions={actions_str}\n\n"
            + "\n\n".join(action_blocks)
            + "\n"
        )

        dst_path = os.path.join(user_apps_dir, filename)
        old_content = ""
        if os.path.exists(dst_path):
            try:
                with open(dst_path, "r", encoding="utf-8") as f:
                    old_content = f.read()
            except Exception:
                pass
        if old_content != content:
            try:
                with open(dst_path, "w", encoding="utf-8") as f:
                    f.write(content)
                updated_any = True
            except Exception as e:
                print(f"[Config] Aviso ao escrever {filename}: {e}")

    # Also google-drive.desktop (use real executable & absolute icon path so GNOME Lock Screen / notifications never fall back to a gear icon)
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    main_py_exec = "/opt/google-drive-linux/main.py" if os.path.exists("/opt/google-drive-linux/main.py") else os.path.join(project_root, "main.py")
    drive_icon_abs = "/opt/google-drive-linux/assets/icons/drive_fs.png"
    if not os.path.exists(drive_icon_abs):
        cand_icon = os.path.join(project_root, "assets", "icons", "drive_fs.png")
        drive_icon_abs = cand_icon if os.path.exists(cand_icon) else "google-drive"

    gd_actions = ["Settings"]
    gd_action_blocks = [
        "[Desktop Action Settings]\n"
        "Name=Configurações do Google Drive\n"
        f"Exec=/usr/bin/python3 {main_py_exec} --settings"
    ]
    for acc_id, acc_data in accounts_info.items():
        disp = account_names.get(acc_id) or acc_data.get("display_name") or acc_data.get("email") or acc_id
        mp = account_mounts.get(acc_id)
        if mp:
            action_id = f"Folder_{acc_id}"
            gd_actions.append(action_id)
            safe_mp = (
                mp.replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("$", "\\$")
                .replace("`", "\\`")
                .replace("%", "%%")
            )
            gd_action_blocks.append(
                f"[Desktop Action {action_id}]\n"
                f"Name=Abrir Pasta ({disp})\n"
                f"Exec=xdg-open \"{safe_mp}\""
            )

    gd_content = (
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Name=Google Drive\n"
        "GenericName=Sincronizador Google Drive\n"
        "Comment=Acesso aos seus arquivos do Google Drive diretamente no Ubuntu\n"
        f"Exec=/usr/bin/python3 {main_py_exec} --open-home\n"
        f"Icon={drive_icon_abs}\n"
        "Terminal=false\n"
        "Type=Application\n"
        "Categories=Network;FileTransfer;Utility;\n"
        "StartupNotify=true\n"
        "StartupWMClass=google-drive\n"
        "Keywords=Google;Drive;Cloud;Nuvem;Backup;Sync;\n"
        f"Actions={';'.join(gd_actions)};\n\n"
        + "\n\n".join(gd_action_blocks)
        + "\n"
    )
    gd_dst = os.path.join(user_apps_dir, "google-drive.desktop")
    try:
        with open(gd_dst, "w", encoding="utf-8") as f:
            f.write(gd_content)
        updated_any = True
    except Exception:
        pass

    if updated_any and shutil.which("update-desktop-database"):
        try:
            subprocess.run(["update-desktop-database", user_apps_dir], stderr=subprocess.DEVNULL, check=False)
        except Exception:
            pass

    return True


def ensure_workspace_apps_installed():
    """
    Install standalone desktop launchers for Google Drive, Google Docs, Google Sheets, and Google Slides,
    along with their icons and MIME type associations (.gdoc, .gsheet, .gslides, .gform).
    """
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        desktop_dir = os.path.join(project_root, "packaging", "desktop")
        icons_dir = os.path.join(project_root, "assets", "icons")

        user_apps_dir = os.path.expanduser("~/.local/share/applications")
        user_mime_pkg_dir = os.path.expanduser("~/.local/share/mime/packages")
        os.makedirs(user_apps_dir, exist_ok=True)
        os.makedirs(user_mime_pkg_dir, exist_ok=True)

        # 1. Install personalized .desktop launchers with multi-account support
        update_workspace_desktop_entries()
        sync_gtk_bookmarks()

        # 2. Install app and mimetype icons across themes
        icon_mappings = [
            ("drive_fs.png", "google-drive.png", None),
            ("docs.png", "google-docs.png", "application-vnd.google-apps.document.png"),
            ("sheets.png", "google-sheets.png", "application-vnd.google-apps.spreadsheet.png"),
            ("slides.png", "google-slides.png", "application-vnd.google-apps.presentation.png"),
        ]
        for theme_name in ("hicolor", "Yaru", "Yaru-dark", "Adwaita"):
            apps_icon_dir = os.path.expanduser(f"~/.local/share/icons/{theme_name}/256x256/apps")
            mime_icon_dir = os.path.expanduser(f"~/.local/share/icons/{theme_name}/256x256/mimetypes")
            os.makedirs(apps_icon_dir, exist_ok=True)
            os.makedirs(mime_icon_dir, exist_ok=True)
            for src_name, app_dst_name, mime_dst_name in icon_mappings:
                src_path = os.path.join(icons_dir, src_name)
                if os.path.exists(src_path):
                    shutil.copy2(src_path, os.path.join(apps_icon_dir, app_dst_name))
                    if mime_dst_name:
                        shutil.copy2(src_path, os.path.join(mime_icon_dir, mime_dst_name))
                        shutil.copy2(src_path, os.path.join(mime_icon_dir, app_dst_name))

        # 3. Install and compile custom MIME definitions (.gdoc, .gsheet, .gslides)
        mime_xml_src = os.path.join(desktop_dir, "google-drive-workspace.xml")
        mime_xml_dst = os.path.join(user_mime_pkg_dir, "google-drive-workspace.xml")
        mime_db_compiled = os.path.expanduser("~/.local/share/mime/application/vnd.google-apps.spreadsheet.xml")
        if os.path.exists(mime_xml_src):
            needs_mime_compile = (
                not os.path.exists(mime_xml_dst)
                or not os.path.exists(mime_db_compiled)
                or os.path.getsize(mime_xml_src) != os.path.getsize(mime_xml_dst)
            )
            shutil.copy2(mime_xml_src, mime_xml_dst)
            if needs_mime_compile:
                subprocess.run(
                    ["update-mime-database", os.path.expanduser("~/.local/share/mime")],
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                subprocess.run(
                    ["update-desktop-database", user_apps_dir],
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                for desktop_id, mtype in (
                    ("google-docs.desktop", "application/vnd.google-apps.document"),
                    ("google-sheets.desktop", "application/vnd.google-apps.spreadsheet"),
                    ("google-slides.desktop", "application/vnd.google-apps.presentation"),
                ):
                    subprocess.run(
                        ["xdg-mime", "default", desktop_id, mtype],
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
    except Exception as e:
        print(f"[Config] Aviso ao configurar aplicativos Docs/Sheets/Slides: {e}")


def load_config() -> Dict[str, Any]:
    """Load configuration from disk or create default."""
    ensure_directories()
    if not os.path.exists(CONFIG_FILE_PATH):
        default_copy = copy.deepcopy(DEFAULT_CONFIG)
        save_config(default_copy)
        return default_copy

    try:
        with open(CONFIG_FILE_PATH, "r", encoding="utf-8") as f:
            user_config = json.load(f)
            merged = copy.deepcopy(DEFAULT_CONFIG)
            if isinstance(user_config, dict):
                merged.update(user_config)
            reconcile_external_disk_mounts(merged, persist=True)
            return merged
    except Exception as e:
        print(f"[Config] Error loading configuration: {e}. Using defaults.")
        return copy.deepcopy(DEFAULT_CONFIG)


def save_config(config: Dict[str, Any]):
    """Save configuration to disk."""
    reconcile_external_disk_mounts(config, persist=False)
    ensure_directories()
    with _CONFIG_WRITE_LOCK:
        _atomic_write_text(CONFIG_FILE_PATH, json.dumps(config, indent=2))
    sync_gtk_bookmarks(config)
    update_workspace_desktop_entries(config)


def suggest_account_mount_point(config: Dict[str, Any], email: str = "", is_primary: bool = False, custom_name: str = "") -> str:
    """Return a suggested mount point for an account (e.g., '<parent>/GoogleDrive - <prefix>' for secondary accounts)."""
    primary_mount = config.get("mount_point", DEFAULT_MOUNT_POINT).rstrip("/")
    parent_dir = os.path.dirname(primary_mount) or os.path.expanduser("~")
    if custom_name and custom_name.strip():
        safe_name = custom_name.strip().replace("/", "-")
        return os.path.join(parent_dir, safe_name)
    if is_primary or not email:
        return primary_mount
    prefix = email.split("@")[0].strip()
    return os.path.join(parent_dir, f"GoogleDrive - {prefix}")


def get_account_display_name(config: Dict[str, Any], account_id: str, email: str = "", is_primary: bool = False) -> str:
    """Return the custom sidebar display name for an account, or derive it from its mount folder."""
    names = config.get("account_names") or {}
    if account_id and account_id in names and names[account_id]:
        return names[account_id]
    mp = get_account_mount_point(config, account_id, email=email, is_primary=is_primary)
    return os.path.basename(mp.rstrip("/")) or "GoogleDrive"


def get_account_mount_point(config: Dict[str, Any], account_id: str, email: str = "", is_primary: bool = False) -> str:
    """Return the configured mount point for a specific account_id, or suggest a default."""
    mounts = config.get("account_mounts") or {}
    if account_id and account_id in mounts and mounts[account_id]:
        return mounts[account_id]
    return suggest_account_mount_point(config, email=email, is_primary=is_primary)


def get_mount_point() -> str:
    """Return active mount point (supporting external HDs and custom paths)."""
    cfg = load_config()
    return cfg.get("mount_point", DEFAULT_MOUNT_POINT)


def get_cache_dir() -> str:
    """Return active cache directory (supporting external HDs and custom paths)."""
    cfg = load_config()
    return cfg.get("cache_dir", CACHE_DIR)
