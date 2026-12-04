"""
Google Drive for Linux - FUSE Virtual File System Engine
Provides an on-demand virtual filesystem mount (similar to Google Drive on Windows/macOS)
Compatible with Linux libfuse3 via fusepy or pyfuse3.
"""
import os
import sys
import glob
import json
import urllib.parse
import errno
import stat
import time
import threading
import ctypes.util
from typing import Dict, Any, Optional, List

# Auto-detect libfuse2 or libfuse3 shared library on Ubuntu 20.04 / 22.04 / 24.04 / 26.04+
if "FUSE_LIBRARY_PATH" not in os.environ:
    _detected_fuse = ctypes.util.find_library("fuse") or ctypes.util.find_library("fuse3")
    if not _detected_fuse:
        for _pattern in (
            "/lib/*-linux-gnu/libfuse.so*",
            "/usr/lib/*-linux-gnu/libfuse.so*",
            "/lib/*-linux-gnu/libfuse3.so*",
            "/usr/lib/*-linux-gnu/libfuse3.so*",
            "/lib64/libfuse*.so*",
        ):
            _matches = sorted(glob.glob(_pattern))
            if _matches:
                _detected_fuse = _matches[0]
                break
    if _detected_fuse:
        os.environ["FUSE_LIBRARY_PATH"] = _detected_fuse

# Try importing fusepy; provide stub if running in environment without libfuse
try:
    from fuse import FUSE, FuseOSError, Operations
except (ImportError, OSError, EnvironmentError):
    # Stub for systems without fusepy or libfuse installed yet
    FUSE = None
    class Operations:
        pass
    class FuseOSError(Exception):
        def __init__(self, errno_val):
            self.errno = errno_val


class GoogleDriveFUSE(Operations):
    def __init__(self, db, cache_manager, api, account_id: str, volume_name: str = "GoogleDrive", mount_point: str = ""):
        self.db = db
        self.cache = cache_manager
        self.api = api
        self.account_id = account_id
        self.volume_name = volume_name or "GoogleDrive"
        self.mount_point = (mount_point or "").rstrip("/")
        self.mount_time = int(time.time())
        self.root_mtime = self.mount_time
        self.open_files: Dict[int, Dict[str, Any]] = {}
        self.fh_counter = 1
        self._synthetic_counter = 0
        self._fh_lock = threading.Lock()
        self._hydrated_dirs = set()
        self._hydrated_lock = threading.Lock()
        self._trash_lock = threading.Lock()
        self._virtual_trash: Dict[str, Dict[str, Any]] = {}
        self._path_cache_lock = threading.Lock()
        self._path_cache: Dict[str, tuple] = {}
        self._path_cache_ttl = 2.0
        self._cached_email: Optional[str] = None
        self._cached_email_ts: float = 0.0
        from core.ignore import IgnoreRulesEngine
        self.ignore_engine = IgnoreRulesEngine()
        self._icon_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "assets", "icons", "drive_fs.png"
        )
        self._thumb_hydrator = None
        if self.mount_point:
            try:
                from core.thumbnails import ThumbnailHydrator, purge_failed_thumbnails_for_mount
                self._thumb_hydrator = ThumbnailHydrator(db, api, account_id, self.mount_point)
                threading.Thread(
                    target=purge_failed_thumbnails_for_mount,
                    args=(self.mount_point,),
                    daemon=True,
                    name=f"ThumbPurge-{account_id[:6]}",
                ).start()
            except Exception:
                pass

    @staticmethod
    def _is_trash_path(path: str) -> bool:
        parts = [p for p in path.strip("/").split("/") if p]
        return bool(parts and parts[0].startswith(".Trash-"))

    @staticmethod
    def _is_trash_files_target(path: str) -> bool:
        parts = [p for p in path.strip("/").split("/") if p]
        return len(parts) >= 3 and parts[0].startswith(".Trash-") and parts[1] == "files"

    def _alloc_fh(self, entry: Dict[str, Any]) -> int:
        with self._fh_lock:
            fh = self.fh_counter
            self.fh_counter += 1
            self.open_files[fh] = entry
            return fh

    def _get_virtual_volume_file(self, path: str) -> Optional[bytes]:
        if path == "/.xdg-volume-info":
            return (
                f"[Volume Info]\n"
                f"Name={self.volume_name}\n"
                f"IconFile=.volume-icon.png\n"
            ).encode("utf-8")
        if path == "/.volume-icon.png" and os.path.exists(self._icon_path):
            try:
                with open(self._icon_path, "rb") as f:
                    return f.read()
            except Exception:
                return None
        return None

    @staticmethod
    def _effective_item_id(item: Dict[str, Any]) -> str:
        """Return targetId for Google Drive shortcuts, otherwise item['id']."""
        if item.get("mime_type") == "application/vnd.google-apps.shortcut" and item.get("shortcut_target_id"):
            return item["shortcut_target_id"]
        return item["id"]

    @staticmethod
    def _effective_mime(item: Dict[str, Any]) -> str:
        """Return targetMimeType for Google Drive shortcuts, otherwise item['mime_type']."""
        if item.get("mime_type") == "application/vnd.google-apps.shortcut" and item.get("shortcut_target_mime"):
            return item["shortcut_target_mime"]
        return item.get("mime_type", "")

    @staticmethod
    def _is_gdoc_mime(mime: str) -> bool:
        """True for native Google Workspace files (Docs/Sheets/Slides/Forms), excluding folders and shortcuts."""
        return (
            mime.startswith("application/vnd.google-apps.")
            and mime not in ("application/vnd.google-apps.folder", "application/vnd.google-apps.shortcut")
        )

    @staticmethod
    def _get_gdoc_extension(mime: str) -> str:
        if "spreadsheet" in mime:
            return ".gsheet"
        if "presentation" in mime:
            return ".gslides"
        if "form" in mime:
            return ".gform"
        return ".gdoc"

    def _get_account_email(self) -> str:
        now = time.monotonic()
        if self._cached_email is not None and (now - self._cached_email_ts) < 60.0:
            return self._cached_email
        email = ""
        try:
            from core.config import ACCOUNTS_FILE_PATH
            if os.path.exists(ACCOUNTS_FILE_PATH):
                with open(ACCOUNTS_FILE_PATH, "r", encoding="utf-8") as f:
                    acc_data = json.load(f)
                email = (acc_data.get(self.account_id) or {}).get("email", "")
        except Exception:
            pass
        self._cached_email = email
        self._cached_email_ts = now
        return email

    def _next_synthetic_id(self, prefix: str = "local") -> str:
        with self._fh_lock:
            self._synthetic_counter += 1
            seq = self._synthetic_counter
        return f"{prefix}_{int(time.time() * 1000)}_{seq}"

    def _build_gdoc_payload(self, item: Dict[str, Any]) -> bytes:
        mime = self._effective_mime(item)
        doc_type = "doc"
        if "spreadsheet" in mime:
            doc_type = "sheet"
        elif "presentation" in mime:
            doc_type = "slide"
        elif "form" in mime:
            doc_type = "form"

        item_id = self._effective_item_id(item)
        if doc_type == "doc":
            url = f"https://docs.google.com/document/d/{item_id}/edit"
        elif doc_type == "sheet":
            url = f"https://docs.google.com/spreadsheets/d/{item_id}/edit"
        elif doc_type == "slide":
            url = f"https://docs.google.com/presentation/d/{item_id}/edit"
        elif doc_type == "form":
            url = f"https://docs.google.com/forms/d/{item_id}/edit"
        else:
            url = f"https://drive.google.com/open?id={item_id}"

        email = self._get_account_email()

        if "hl=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}hl=pt-BR"

        if email and "authuser=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}authuser={urllib.parse.quote(email)}"

        payload = {
            "gd_type": doc_type,
            "doc_id": item_id,
            "url": url,
            "title": item.get("name", ""),
            "account_id": self.account_id,
            "email": email,
        }
        return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

    @staticmethod
    def _strip_virtual_ext(part: str) -> str:
        real_name = part
        if not part.startswith("."):
            for ext in (".gdoc", ".gsheet", ".gslides", ".gform", ".desktop"):
                if part.endswith(ext):
                    real_name = part[:-len(ext)]
                    break
        return real_name

    def _lookup_child_in_parent(self, parent_id: str, part: str) -> Optional[Dict[str, Any]]:
        real_name = self._strip_virtual_ext(part)
        item = self.db.get_item_by_path(parent_id, real_name, account_id=self.account_id)
        if not item and real_name != part:
            item = self.db.get_item_by_path(parent_id, part, account_id=self.account_id)
        if not item and " (" in real_name:
            import re
            m = re.match(r"^(.*?)\s*\(\d+\)(\.[^.]*)?$", real_name)
            if m:
                base_orig = m.group(1) + (m.group(2) or "")
                item = self.db.get_item_by_path(parent_id, base_orig, account_id=self.account_id)
        return item

    def _invalidate_path_cache(self, path: Optional[str] = None):
        with self._path_cache_lock:
            if path is None:
                self._path_cache.clear()
            else:
                self._path_cache.pop(path, None)
                self._path_cache.pop(path.rstrip("/"), None)

    def _resolve_item(self, path: str) -> Optional[Dict[str, Any]]:
        """Resolve a POSIX path (My Drive, /Compartilhados comigo, /Drives compartilhados, or shortcuts) to SQLite."""
        now_mono = time.monotonic()
        with self._path_cache_lock:
            cached = self._path_cache.get(path)
            if cached is not None and (now_mono - cached[0]) <= self._path_cache_ttl:
                return cached[1]

        res = self._resolve_item_uncached(path)
        if res is not None:
            with self._path_cache_lock:
                if len(self._path_cache) > 1024:
                    self._path_cache.clear()
                self._path_cache[path] = (now_mono, res)
        return res

    def _resolve_item_uncached(self, path: str) -> Optional[Dict[str, Any]]:
        """Uncached POSIX path lookup against SQLite."""
        if path in ("/", ""):
            return {
                "id": "root",
                "name": "root",
                "is_directory": 1,
                "size": 0,
                "modified_time": self.root_mtime,
                "can_add_children": 1,
                "can_edit": 1,
                "can_rename": 0,
                "can_trash": 0,
            }
        if path == "/Compartilhados comigo":
            return {
                "id": "__shared__",
                "name": "Compartilhados comigo",
                "is_directory": 1,
                "size": 0,
                "modified_time": self.mount_time,
                "can_add_children": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
            }
        if path == "/Drives compartilhados":
            return {
                "id": "__shared_drives__",
                "name": "Drives compartilhados",
                "is_directory": 1,
                "size": 0,
                "modified_time": self.mount_time,
                "can_add_children": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
            }
        if path == "/Com estrela":
            return {
                "id": "__starred__",
                "name": "Com estrela",
                "is_directory": 1,
                "size": 0,
                "modified_time": self.mount_time,
                "can_add_children": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
            }
        if path == "/Lixeira":
            return {
                "id": "__trash_view__",
                "name": "Lixeira",
                "is_directory": 1,
                "size": 0,
                "modified_time": self.mount_time,
                "can_add_children": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
            }
        vdata = self._get_virtual_volume_file(path)
        if vdata is not None:
            return {
                "id": f"__virtual__{path}",
                "name": os.path.basename(path),
                "is_directory": 0,
                "size": len(vdata),
                "modified_time": self.mount_time,
                "can_edit": 0,
                "_virtual_bytes": vdata,
            }

        parts = [p for p in path.strip("/").split("/") if p]
        if not parts:
            return None

        current_parent = "root"
        item = None

        # 1. /Compartilhados comigo/<shared_root>/<subpath...>
        if parts[0] == "Compartilhados comigo":
            subparts = parts[1:]
            if not subparts:
                return self._resolve_item("/Compartilhados comigo")
            first = subparts[0]
            real_first = self._strip_virtual_ext(first)
            item = self.db.get_shared_item_by_name(self.account_id, real_first)
            if not item and real_first != first:
                item = self.db.get_shared_item_by_name(self.account_id, first)
            if not item and " (" in real_first:
                import re
                m = re.match(r"^(.*?)\s*\(\d+\)(\.[^.]*)?$", real_first)
                if m:
                    base_orig = m.group(1) + (m.group(2) or "")
                    item = self.db.get_shared_item_by_name(self.account_id, base_orig)
            if not item:
                return None
            current_parent = self._effective_item_id(item)
            parts = subparts[1:]

        # 2. /Drives compartilhados/<drive_name>/<subpath...>
        elif parts[0] == "Drives compartilhados":
            subparts = parts[1:]
            if not subparts:
                return self._resolve_item("/Drives compartilhados")
            drive = self.db.get_shared_drive_by_name(self.account_id, subparts[0])
            if not drive:
                return None
            try:
                dcaps = json.loads(drive.get("capabilities_json") or "{}")
            except Exception:
                dcaps = {}
            drive_item = {
                "id": drive["id"],
                "name": drive["name"],
                "is_directory": 1,
                "drive_id": drive["id"],
                "size": 0,
                "modified_time": drive.get("updated_at") or self.mount_time,
                "can_add_children": 1 if dcaps.get("canAddChildren", True) else 0,
                "can_edit": 1 if dcaps.get("canEdit", True) else 0,
                "can_rename": 0,
                "can_trash": 0,
                "_is_shared_drive_root": True,
            }
            if len(subparts) == 1:
                return drive_item
            item = drive_item
            current_parent = drive["id"]
            parts = subparts[1:]

        # 2b. /Com estrela/<starred_item>/<subpath...>
        elif parts[0] == "Com estrela":
            subparts = parts[1:]
            if not subparts:
                return self._resolve_item_uncached("/Com estrela")
            first = self._strip_virtual_ext(subparts[0])
            item = self.db.get_starred_item_by_name(self.account_id, first)
            if not item and first != subparts[0]:
                item = self.db.get_starred_item_by_name(self.account_id, subparts[0])
            if not item:
                return None
            current_parent = self._effective_item_id(item)
            parts = subparts[1:]

        # 2c. /Lixeira/<trashed_item> (read-only preview of Google Drive Trash)
        elif parts[0] == "Lixeira":
            subparts = parts[1:]
            if not subparts:
                return self._resolve_item_uncached("/Lixeira")
            first = self._strip_virtual_ext(subparts[0])
            item = self.db.get_trashed_item_by_name(self.account_id, first)
            if not item and first != subparts[0]:
                item = self.db.get_trashed_item_by_name(self.account_id, subparts[0])
            if not item:
                return None
            item = dict(item)
            item["can_edit"] = 0
            item["can_add_children"] = 0
            item["can_rename"] = 0
            item["can_trash"] = 0
            return item if len(subparts) == 1 else None

        # 3. Traverse remaining path segments (following folder shortcuts transparently)
        for part in parts:
            item = self._lookup_child_in_parent(current_parent, part)
            if not item:
                return None
            current_parent = self._effective_item_id(item)

        return item

    # --- Filesystem Methods ---

    def getattr(self, path: str, fh=None) -> Dict[str, Any]:
        uid = os.getuid()
        gid = os.getgid()

        if self._is_trash_path(path):
            with self._trash_lock:
                v_entry = self._virtual_trash.get(path)
            if v_entry is None:
                raise FuseOSError(errno.ENOENT)
            mtime = v_entry.get("mtime", self.mount_time)
            if v_entry.get("is_dir"):
                return {
                    "st_mode": stat.S_IFDIR | v_entry.get("mode", 0o700),
                    "st_nlink": 2,
                    "st_size": 4096,
                    "st_uid": uid,
                    "st_gid": gid,
                    "st_ctime": mtime,
                    "st_mtime": mtime,
                    "st_atime": mtime,
                }
            return {
                "st_mode": stat.S_IFREG | v_entry.get("mode", 0o600),
                "st_nlink": 1,
                "st_size": len(v_entry.get("data", b"")),
                "st_uid": uid,
                "st_gid": gid,
                "st_ctime": mtime,
                "st_mtime": mtime,
                "st_atime": mtime,
            }

        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)

        mtime = item.get("modified_time") or self.mount_time

        if item.get("is_directory"):
            dir_mode = 0o755 if item.get("can_add_children", 1) else 0o555
            return {
                "st_mode": stat.S_IFDIR | dir_mode,
                "st_nlink": 2,
                "st_size": 4096,
                "st_uid": uid,
                "st_gid": gid,
                "st_ctime": mtime,
                "st_mtime": mtime,
                "st_atime": mtime
            }
        else:
            # Resolve shortcut target metadata if this is a shortcut to a file
            eff_item = item
            if item.get("mime_type") == "application/vnd.google-apps.shortcut" and item.get("shortcut_target_id"):
                target_item = self.db.get_item(item["shortcut_target_id"])
                if target_item:
                    eff_item = target_item

            mime = self._effective_mime(eff_item)
            is_gdoc = self._is_gdoc_mime(mime)
            can_edit = eff_item.get("can_edit", 1) if eff_item is not item else item.get("can_edit", 1)
            file_mode = 0o644 if can_edit else 0o444
            if is_gdoc:
                size = len(self._build_gdoc_payload(item))
            else:
                size = eff_item.get("size") or item.get("size") or 0

            return {
                "st_mode": stat.S_IFREG | file_mode,
                "st_nlink": 1,
                "st_size": size,
                "st_uid": uid,
                "st_gid": gid,
                "st_ctime": mtime,
                "st_mtime": mtime,
                "st_atime": mtime
            }

    def chmod(self, path: str, mode: int):
        if self._is_trash_path(path):
            with self._trash_lock:
                v_entry = self._virtual_trash.get(path)
                if v_entry is None:
                    raise FuseOSError(errno.ENOENT)
                v_entry["mode"] = mode & 0o7777
            return 0
        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)
        return 0

    def chown(self, path: str, uid: int, gid: int):
        if self._is_trash_path(path):
            with self._trash_lock:
                if path not in self._virtual_trash:
                    raise FuseOSError(errno.ENOENT)
            return 0
        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)
        return 0

    def utimens(self, path: str, times=None):
        mtime = int(times[1]) if times else int(time.time())
        if self._is_trash_path(path):
            with self._trash_lock:
                v_entry = self._virtual_trash.get(path)
                if v_entry is not None:
                    v_entry["mtime"] = mtime
            return 0
        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)
        if not str(item.get("id", "")).startswith("__"):
            try:
                self.db.update_item_mtime(item["id"], mtime)
            except Exception:
                pass
        return 0

    def truncate(self, path: str, length: int, fh=None):
        if self._is_trash_path(path):
            with self._trash_lock:
                v_entry = self._virtual_trash.get(path)
                if v_entry is None:
                    raise FuseOSError(errno.ENOENT)
                data = bytearray(v_entry.get("data", b""))
                if length < len(data):
                    del data[length:]
                elif length > len(data):
                    data.extend(b"\0" * (length - len(data)))
                v_entry["data"] = bytes(data)
            return 0

        if fh is not None:
            with self._fh_lock:
                file_info = self.open_files.get(fh)
            if file_info and file_info.get("write_buffer") is not None:
                buf = file_info["write_buffer"]
                if length < len(buf):
                    del buf[length:]
                elif length > len(buf):
                    buf.extend(b"\0" * (length - len(buf)))
                return 0

        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)
        if not str(item.get("id", "")).startswith("__"):
            try:
                self.db.update_item_size(item["id"], length)
            except Exception:
                pass
        return 0

    def access(self, path: str, amode: int):
        if self._is_trash_path(path):
            with self._trash_lock:
                if path not in self._virtual_trash:
                    raise FuseOSError(errno.ENOENT)
            return 0
        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)
        return 0

    def statfs(self, path: str) -> Dict[str, Any]:
        """Return filesystem capacity statistics for df, Nautilus, and GIO using real account quota when available."""
        block_size = 4096
        total_bytes = 1024 * 1024 * 1024 * 1024
        free_bytes = 800 * 1024 * 1024 * 1024
        try:
            for acc in self.db.get_accounts():
                if acc.get("account_id") == self.account_id:
                    t = int(acc.get("storage_total") or 0)
                    u = int(acc.get("storage_used") or 0)
                    if t > 0:
                        total_bytes = t
                        free_bytes = max(0, t - u)
                    break
        except Exception:
            pass
        total_blocks = max(1, total_bytes // block_size)
        free_blocks = max(0, free_bytes // block_size)
        return {
            "f_bsize": block_size,
            "f_frsize": block_size,
            "f_blocks": total_blocks,
            "f_bfree": free_blocks,
            "f_bavail": free_blocks,
            "f_files": 1000000,
            "f_ffree": 900000,
            "f_favail": 900000,
            "f_flag": 0,
            "f_namemax": 255,
        }

    def readdir(self, path: str, fh) -> List[str]:
        if self._is_trash_path(path):
            clean = path.rstrip("/")
            with self._trash_lock:
                if clean not in self._virtual_trash or not self._virtual_trash[clean].get("is_dir"):
                    raise FuseOSError(errno.ENOENT)
                prefix = clean + "/"
                dirents = [".", ".."]
                for k in self._virtual_trash:
                    if k.startswith(prefix):
                        rest = k[len(prefix):]
                        if rest and "/" not in rest:
                            dirents.append(rest)
                return dirents

        item = self._resolve_item(path)
        if not item or not item.get("is_directory"):
            raise FuseOSError(errno.ENOENT)

        dirents = [".", ".."]
        if item["id"] == "__shared_drives__":
            drives = self.db.get_shared_drives(account_id=self.account_id)
            seen_drv = set()
            for d in drives:
                dname = (d.get("name") or d["id"]).replace("/", "／")
                if dname not in seen_drv:
                    seen_drv.add(dname)
                    dirents.append(dname)
            return dirents

        effective_dir_id = self._effective_item_id(item)
        if item["id"] == "__shared__":
            children = self.db.get_shared_items(account_id=self.account_id)
        elif item["id"] == "__starred__":
            children = self.db.get_starred_items(account_id=self.account_id)
        elif item["id"] == "__trash_view__":
            children = self.db.get_trashed_items(account_id=self.account_id)
        else:
            children = self.db.get_children(effective_dir_id, account_id=self.account_id)
            if item["id"] == "root":
                for vname, check_fn in (
                    ("Compartilhados comigo", lambda: self.db.get_shared_items(account_id=self.account_id)),
                    ("Drives compartilhados", lambda: self.db.get_shared_drives(account_id=self.account_id)),
                    ("Com estrela", lambda: self.db.get_starred_items(account_id=self.account_id)),
                    ("Lixeira", lambda: self.db.get_trashed_items(account_id=self.account_id, limit=1)),
                ):
                    try:
                        if check_fn():
                            dirents.append(vname)
                    except Exception:
                        pass

        # On-demand folder hydration if directory appears empty and hasn't been fetched yet
        should_hydrate = False
        if (
            not children
            and not str(effective_dir_id).startswith("__")
            and hasattr(self.api, "list_files")
        ):
            with self._hydrated_lock:
                if effective_dir_id not in self._hydrated_dirs:
                    self._hydrated_dirs.add(effective_dir_id)
                    should_hydrate = True

        if should_hydrate:
            try:
                drv_id = item.get("drive_id") or ""
                if drv_id and hasattr(self.api, "list_shared_drive_files"):
                    resp = self.api.list_shared_drive_files(drv_id, parent_id=effective_dir_id, page_size=200)
                else:
                    resp = self.api.list_files(q=f"'{effective_dir_id}' in parents and trashed = false", page_size=200)
                if getattr(self.api, "last_request_failed", False):
                    with self._hydrated_lock:
                        self._hydrated_dirs.discard(effective_dir_id)
                files = resp.get("files", [])
                if files:
                    now = int(time.time())
                    batch = []
                    for f in files:
                        fmime = f.get("mimeType", "")
                        sdet = f.get("shortcutDetails") or {}
                        st_id = sdet.get("targetId", "") or ""
                        st_mime = sdet.get("targetMimeType", "") or ""
                        is_dir = 1 if (
                            fmime == "application/vnd.google-apps.folder"
                            or (fmime == "application/vnd.google-apps.shortcut" and st_mime == "application/vnd.google-apps.folder")
                        ) else 0
                        caps = f.get("capabilities") or {}
                        owned_by_me = 1 if f.get("ownedByMe", True) else 0
                        batch.append({
                            "id": f["id"],
                            "account_id": self.account_id,
                            "name": f["name"],
                            "parent_id": effective_dir_id,
                            "mime_type": fmime,
                            "is_directory": is_dir,
                            "size": int(f.get("size", 0)),
                            "md5_checksum": f.get("md5Checksum", ""),
                            "modified_time": now,
                            "created_time": now,
                            "is_pinned": 0,
                            "is_trashed": 0,
                            "sync_status": "online_only",
                            "local_cache_path": None,
                            "is_shared": 1 if f.get("shared") else 0,
                            "shared_with_me": 0,
                            "owned_by_me": owned_by_me,
                            "can_edit": 1 if caps.get("canEdit", True) else 0,
                            "can_add_children": 1 if caps.get("canAddChildren", True if is_dir else False) else 0,
                            "can_trash": 1 if caps.get("canTrash", True) else 0,
                            "can_rename": 1 if caps.get("canRename", True) else 0,
                            "can_share": 1 if caps.get("canShare", True) else 0,
                            "shortcut_target_id": st_id,
                            "shortcut_target_mime": st_mime,
                            "web_view_link": f.get("webViewLink", ""),
                            "drive_id": f.get("driveId") or drv_id,
                            "thumbnail_link": f.get("thumbnailLink", ""),
                        })
                    self.db.upsert_items_batch(batch)
                    children = self.db.get_children(effective_dir_id, account_id=self.account_id)
            except Exception:
                with self._hydrated_lock:
                    self._hydrated_dirs.discard(effective_dir_id)

        seen_names = set()
        display_names: Dict[str, str] = {}
        for child in children:
            name = child["name"]
            # Sanitize forward slashes in filenames to prevent POSIX / glibc EIO errors
            if "/" in name:
                name = name.replace("/", "／")
            # Append native Google Workspace extension (.gdoc, .gsheet, .gslides, .gform) so Linux MIME opens the installed app
            eff_mime = self._effective_mime(child)
            if not child.get("is_directory") and self._is_gdoc_mime(eff_mime):
                ext = self._get_gdoc_extension(eff_mime)
                if not name.endswith(ext):
                    name = f"{name}{ext}"

            # Deduplicate identical names in the same folder if Google Drive has duplicates
            if name in seen_names:
                base, ext_part = os.path.splitext(name)
                counter = 2
                alt_name = f"{base} ({counter}){ext_part}"
                while alt_name in seen_names:
                    counter += 1
                    alt_name = f"{base} ({counter}){ext_part}"
                name = alt_name

            seen_names.add(name)
            display_names[child["id"]] = name
            dirents.append(name)

        # Asynchronously hydrate Freedesktop thumbnails from Google Drive thumbnailLink
        if self._thumb_hydrator and children:
            try:
                self._thumb_hydrator.hydrate_directory(item["id"], path, children, display_names)
            except Exception:
                pass

        return dirents

    def open(self, path: str, flags: int) -> int:
        if self._is_trash_path(path):
            with self._trash_lock:
                v_entry = self._virtual_trash.get(path)
                if v_entry is None:
                    raise FuseOSError(errno.ENOENT)
                buf = bytearray(v_entry.get("data", b"")) if (flags & (os.O_WRONLY | os.O_RDWR)) else None
            return self._alloc_fh({
                "item": {"id": f"__trash__{path}", "name": os.path.basename(path)},
                "path": path,
                "flags": flags,
                "write_buffer": buf,
                "is_virtual_trash": True,
            })

        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)

        wants_write = bool(flags & (os.O_WRONLY | os.O_RDWR))
        if wants_write:
            if str(item["id"]).startswith("__") or item.get("can_edit", 1) == 0:
                raise FuseOSError(errno.EACCES)

        write_buf = None
        if wants_write:
            if not (flags & os.O_TRUNC) and (item.get("size") or 0) > 0 and (item.get("size") or 0) <= 32 * 1024 * 1024:
                try:
                    existing = self.cache.read(self._effective_item_id(item), 0, int(item["size"]), int(item["size"]))
                    write_buf = bytearray(existing)
                except Exception:
                    write_buf = bytearray()
            else:
                write_buf = bytearray()

        return self._alloc_fh({
            "item": item,
            "path": path,
            "flags": flags,
            "write_buffer": write_buf,
            "dirty": False,
            "is_new_file": False,
            "lock": threading.Lock(),
        })

    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        with self._fh_lock:
            file_info = self.open_files.get(fh)

        if self._is_trash_path(path) or (file_info and file_info.get("is_virtual_trash")):
            with self._trash_lock:
                v_entry = self._virtual_trash.get(path)
                if v_entry is None:
                    raise FuseOSError(errno.ENOENT)
                vdata = v_entry.get("data", b"")
            return vdata[offset:offset + size]

        if not file_info:
            item = self._resolve_item(path)
        else:
            item = file_info["item"]

        if not item:
            raise FuseOSError(errno.ENOENT)

        if "_virtual_bytes" in item:
            vdata = item["_virtual_bytes"]
            return vdata[offset:offset + size]

        eff_mime = self._effective_mime(item)
        # Google Docs/Sheets/Slides native JSON descriptor (associated with installed Google Workspace apps)
        if self._is_gdoc_mime(eff_mime):
            gdoc_bytes = self._build_gdoc_payload(item)
            return gdoc_bytes[offset:offset + size]

        read_id = self._effective_item_id(item)
        total_size = item.get("size") or 0
        if read_id != item["id"]:
            target_item = self.db.get_item(read_id)
            if target_item and target_item.get("size"):
                total_size = target_item["size"]
        # Stream slice via Chunked Sparse Cache Manager
        try:
            return self.cache.read(read_id, offset, size, total_size)
        except OSError:
            raise FuseOSError(errno.EIO)

    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        with self._fh_lock:
            file_info = self.open_files.get(fh)
        if not file_info or file_info["write_buffer"] is None:
            raise FuseOSError(errno.EBADF)

        fh_lock = file_info.get("lock")
        if fh_lock is None:
            fh_lock = threading.Lock()
            file_info["lock"] = fh_lock
        with fh_lock:
            buf = file_info["write_buffer"]
            if offset > len(buf):
                buf.extend(b"\0" * (offset - len(buf)))
            buf[offset:offset + len(data)] = data
            file_info["dirty"] = True
            if file_info.get("is_virtual_trash"):
                with self._trash_lock:
                    v_entry = self._virtual_trash.get(file_info["path"])
                    if v_entry is not None:
                        v_entry["data"] = bytes(buf)
                        v_entry["mtime"] = int(time.time())
        return len(data)

    def flush(self, path: str, fh: int):
        with self._fh_lock:
            file_info = self.open_files.get(fh)
        if not file_info:
            return
        if file_info.get("is_virtual_trash"):
            if file_info["write_buffer"] is not None:
                with self._trash_lock:
                    v_entry = self._virtual_trash.get(file_info["path"])
                    if v_entry is not None:
                        v_entry["data"] = bytes(file_info["write_buffer"])
            return
        fh_lock = file_info.get("lock")
        if fh_lock is None:
            fh_lock = threading.Lock()
            file_info["lock"] = fh_lock
        with fh_lock:
            buf = file_info["write_buffer"]
            if buf is None:
                return
            is_dirty = file_info.get("dirty", False)
            should_commit = is_dirty or file_info.get("is_new_file", False)
            if not should_commit:
                return
            item = file_info["item"]
            data = bytes(buf)
            file_info["dirty"] = False
            file_info["is_new_file"] = False
        rel_path = path.lstrip("/")
        if self.ignore_engine.is_ignored(rel_path, is_dir=False):
            return
        local_cache_path = self.cache.write_direct(item["id"], data)
        try:
            self.db.update_item_size(item["id"], len(data))
        except Exception:
            pass
        is_new = str(item["id"]).startswith("local_")
        self.db.queue_operation(
            account_id=self.account_id,
            op_type="upload_new" if is_new else "upload_modify",
            item_id=item["id"],
            source_path=local_cache_path,
            target_path=item.get("parent_id", "root") if is_new else None,
            total_bytes=len(data),
        )

    def release(self, path: str, fh: int):
        self.flush(path, fh)
        with self._fh_lock:
            self.open_files.pop(fh, None)

    def create(self, path: str, mode: int, fi=None) -> int:
        if self._is_trash_path(path):
            now = int(time.time())
            with self._trash_lock:
                self._virtual_trash[path] = {
                    "is_dir": False,
                    "mode": mode & 0o7777,
                    "mtime": now,
                    "data": b"",
                }
            return self._alloc_fh({
                "item": {"id": f"__trash__{path}", "name": os.path.basename(path)},
                "path": path,
                "flags": os.O_WRONLY | os.O_CREAT,
                "write_buffer": bytearray(),
                "is_virtual_trash": True,
            })

        self.root_mtime = int(time.time())
        parent_path, name = os.path.split(path)
        parent_item = self._resolve_item(parent_path)
        if not parent_item:
            raise FuseOSError(errno.ENOENT)
        if str(parent_item["id"]).startswith("__") or parent_item.get("can_add_children", 1) == 0:
            raise FuseOSError(errno.EACCES)

        effective_parent_id = self._effective_item_id(parent_item)
        # Temporary client-side synthetic ID
        new_id = self._next_synthetic_id("local")
        new_item = {
            "id": new_id,
            "account_id": self.account_id,
            "name": name,
            "parent_id": effective_parent_id,
            "mime_type": "application/octet-stream",
            "is_directory": 0,
            "size": 0,
            "md5_checksum": "",
            "modified_time": int(time.time()),
            "created_time": int(time.time()),
            "is_pinned": 0,
            "is_trashed": 0,
            "drive_id": parent_item.get("drive_id", ""),
            "sync_status": "syncing",
            "local_cache_path": None
        }
        self.db.upsert_item(new_item)
        self._invalidate_path_cache()

        return self._alloc_fh({
            "item": new_item,
            "path": path,
            "flags": os.O_WRONLY | os.O_CREAT,
            "write_buffer": bytearray(),
            "dirty": False,
            "is_new_file": True,
            "lock": threading.Lock(),
        })

    def mkdir(self, path: str, mode: int):
        if self._is_trash_path(path):
            clean = path.rstrip("/")
            now = int(time.time())
            with self._trash_lock:
                self._virtual_trash[clean] = {
                    "is_dir": True,
                    "mode": mode & 0o7777,
                    "mtime": now,
                }
            return

        self.root_mtime = int(time.time())
        parent_path, name = os.path.split(path)
        parent_item = self._resolve_item(parent_path)
        if not parent_item:
            raise FuseOSError(errno.ENOENT)
        if str(parent_item["id"]).startswith("__") or parent_item.get("can_add_children", 1) == 0:
            raise FuseOSError(errno.EACCES)

        effective_parent_id = self._effective_item_id(parent_item)
        new_id = self._next_synthetic_id("local_dir")
        new_dir = {
            "id": new_id,
            "account_id": self.account_id,
            "name": name,
            "parent_id": effective_parent_id,
            "mime_type": "application/vnd.google-apps.folder",
            "is_directory": 1,
            "size": 0,
            "md5_checksum": "",
            "modified_time": int(time.time()),
            "created_time": int(time.time()),
            "is_pinned": 0,
            "is_trashed": 0,
            "drive_id": parent_item.get("drive_id", ""),
            "sync_status": "syncing",
            "local_cache_path": None
        }
        self.db.upsert_item(new_dir)
        self._invalidate_path_cache()
        if not self.ignore_engine.is_ignored(path.lstrip("/"), is_dir=True):
            self.db.queue_operation(
                account_id=self.account_id,
                op_type="mkdir",
                item_id=new_id,
                target_path=name
            )

    def unlink(self, path: str):
        if self._is_trash_path(path):
            clean = path.rstrip("/")
            with self._trash_lock:
                if clean in self._virtual_trash:
                    del self._virtual_trash[clean]
                    return
            raise FuseOSError(errno.ENOENT)

        self.root_mtime = int(time.time())
        item = self._resolve_item(path)
        if not item:
            raise FuseOSError(errno.ENOENT)
        if str(item["id"]).startswith("__") or item.get("_is_shared_drive_root"):
            raise FuseOSError(errno.EACCES)
        if item.get("can_trash", 1) == 0 and item.get("owned_by_me", 1) == 0 and item.get("parent_id") != "root":
            raise FuseOSError(errno.EACCES)

        # Local-only synthetic items (never synced to Drive) are cleaned locally without Drive API calls
        if str(item["id"]).startswith("local_"):
            self.db.delete_synthetic_item(item["id"])
            self._invalidate_path_cache()
            return

        # Optimistically mark trashed in SQLite immediately so Nautilus reflects deletion right away
        self.db.mark_tree_trashed(item["id"], True)
        self._invalidate_path_cache()
        self.db.queue_operation(
            account_id=self.account_id,
            op_type="delete",
            item_id=item["id"],
            source_path=item.get("parent_id", "root"),
            target_path=item.get("name", ""),
        )

    def rmdir(self, path: str):
        self.unlink(path)

    def rename(self, old: str, new: str):
        old_clean = old.rstrip("/")
        new_clean = new.rstrip("/")

        # 1. Internal renames inside virtual /.Trash-* (e.g. .trashinfo.RANDOM -> .trashinfo)
        if self._is_trash_path(old_clean) and self._is_trash_path(new_clean):
            with self._trash_lock:
                v_entry = self._virtual_trash.pop(old_clean, None)
                if v_entry is None:
                    raise FuseOSError(errno.ENOENT)
                self._virtual_trash[new_clean] = v_entry
            return

        # 2. Nautilus / GIO "Move to Trash" -> rename("/item", "/.Trash-1000/files/item")
        #    Intercept and move directly to Google Drive Trash (or removeParents for shared items)!
        if not self._is_trash_path(old_clean) and self._is_trash_files_target(new_clean):
            self.unlink(old_clean)
            # Clean up matching ephemeral .trashinfo entry so Linux Trash doesn't keep a broken ghost link
            trash_parts = [p for p in new_clean.strip("/").split("/") if p]
            if len(trash_parts) >= 3:
                trash_info_path = f"/{trash_parts[0]}/info/{trash_parts[2]}.trashinfo"
                with self._trash_lock:
                    self._virtual_trash.pop(trash_info_path, None)
            return

        self.root_mtime = int(time.time())
        item = self._resolve_item(old_clean)
        if not item:
            raise FuseOSError(errno.ENOENT)
        if str(item["id"]).startswith("__") or item.get("_is_shared_drive_root"):
            raise FuseOSError(errno.EACCES)
        new_parent_path, new_name = os.path.split(new_clean)
        new_parent = self._resolve_item(new_parent_path)
        if not new_parent:
            raise FuseOSError(errno.ENOENT)
        if str(new_parent["id"]).startswith("__"):
            raise FuseOSError(errno.EACCES)

        old_parent_id = item.get("parent_id", "root")
        new_parent_id = self._effective_item_id(new_parent)

        if new_name != item.get("name") and item.get("can_rename", 1) == 0:
            raise FuseOSError(errno.EACCES)
        if old_parent_id != new_parent_id and new_parent.get("can_add_children", 1) == 0:
            raise FuseOSError(errno.EACCES)

        # Update SQLite immediately so Nautilus reflects rename/move instantaneously
        self.db.update_item_name_and_parent(item["id"], new_name, new_parent_id)
        self._invalidate_path_cache()

        if str(item["id"]).startswith("local_"):
            return

        if old_parent_id != new_parent_id:
            self.db.queue_operation(
                account_id=self.account_id,
                op_type="rename",
                item_id=item["id"],
                source_path=f"move:{old_parent_id}->{new_parent_id}",
                target_path=new_name,
            )
        else:
            self.db.queue_operation(
                account_id=self.account_id,
                op_type="rename",
                item_id=item["id"],
                source_path=item["name"],
                target_path=new_name,
            )


def _sync_gtk_bookmark(mount_point: str = "", enable_bookmark: bool = True):
    """Ensure Nautilus and GTK FileChooser sidebars show all configured Google Drive accounts."""
    try:
        from core.config import sync_gtk_bookmarks
        sync_gtk_bookmarks()
    except Exception as e:
        print(f"[VFS] Erro ao sincronizar favoritos do GTK: {e}")


def mount_fuse(mount_point: str, db, cache_manager, api, account_id: str, foreground: bool = False, volume_name: str = ""):
    """Mount the Google Drive FUSE filesystem on Ubuntu (with automatic fallback for AppArmor /run/media)."""
    from core.config import unmount_fuse_path
    fallback_mount = os.path.expanduser(f"~/.cache/google-drive-linux/fuse_mnt_{account_id}")
    unmount_fuse_path(mount_point, remove_if_empty=False)
    unmount_fuse_path(fallback_mount, remove_if_empty=False)

    if os.path.islink(mount_point):
        try:
            os.unlink(mount_point)
        except OSError:
            pass

    os.makedirs(mount_point, exist_ok=True)
    try:
        db.cleanup_stale_junk_items()
    except Exception:
        pass
    vol_label = volume_name or os.path.basename(mount_point.rstrip("/")) or "GoogleDrive"
    fs = GoogleDriveFUSE(db, cache_manager, api, account_id, volume_name=vol_label, mount_point=mount_point)
    print(f"[VFS] Montando Google Drive ({vol_label}) em: {mount_point}")
    try:
        _sync_gtk_bookmark(mount_point, enable_bookmark=True)
        if FUSE is not None:
            FUSE(fs, mount_point, nothreads=False, foreground=foreground, allow_other=False)
    except Exception as e:
        print(f"[VFS] Montagem direta em '{mount_point}' bloqueada pelo AppArmor ({e}); ativando ponte FUSE transparente...")
        try:
            os.makedirs(fallback_mount, exist_ok=True)
            if os.path.isdir(mount_point) and not os.path.islink(mount_point):
                if not os.listdir(mount_point):
                    os.rmdir(mount_point)
            if not os.path.exists(mount_point) and not os.path.islink(mount_point):
                os.symlink(fallback_mount, mount_point)
            _sync_gtk_bookmark(mount_point, enable_bookmark=True)
            if FUSE is not None:
                FUSE(fs, fallback_mount, nothreads=False, foreground=foreground, allow_other=False)
        except Exception as e2:
            print(f"[VFS] Erro ao montar FUSE no fallback: {e2}")
