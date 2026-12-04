"""
Google Drive for Linux - Hybrid Local Selective Sync Engine (LSS / CSS)
Synchronizes any real local directory with a Google Drive folder in:
  - TWO_WAY: Bidirectional sync with MD5 File Matching & 4-case Conflict Resolution
  - UPLOAD_ONLY: 1-way local-to-cloud backup (never deletes local files)
  - DOWNLOAD_ONLY: 1-way cloud-to-local offline mirror
Includes external-drive disconnect protection, empty-root guard, .gitignore rules,
Google Docs offline export (.odt/.docx), and OS Trash safety for remote deletions.
"""
import ctypes
import ctypes.util
import os
import select
import time
import threading
from typing import Dict, Any, Optional, Set, List

from core.db import MetadataDB
from core.api import DriveAPI
from core.ignore import IgnoreRulesEngine
from core.conflicts import (
    ConflictResolver,
    compute_file_md5,
    make_conflict_copy_name,
    move_to_os_trash,
)
from core.docs_converter import is_google_workspace_doc, export_document_offline


# Linux inotify constants (zero external dependencies)
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_NONBLOCK = 0x00000800
_IN_CLOEXEC = 0x00080000
_WATCH_MASK = _IN_CLOSE_WRITE | _IN_MOVED_FROM | _IN_MOVED_TO | _IN_CREATE | _IN_DELETE


class LinuxInotifyWatcher:
    """Zero-dependency Linux inotify watcher using libc via ctypes, with graceful fallback."""

    def __init__(self, on_change_event: threading.Event, max_watches: int = 512):
        self.on_change_event = on_change_event
        self.max_watches = max_watches
        self._libc = None
        self._fd = -1
        self._watched_paths: Dict[str, int] = {}
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._init_libc()

    def _init_libc(self):
        try:
            libc_name = ctypes.util.find_library("c") or "libc.so.6"
            libc = ctypes.CDLL(libc_name, use_errno=True)
            if not hasattr(libc, "inotify_init1") or not hasattr(libc, "inotify_add_watch"):
                return
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
            fd = libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
            if fd >= 0:
                self._libc = libc
                self._fd = fd
        except Exception:
            self._libc = None
            self._fd = -1

    @property
    def available(self) -> bool:
        return self._fd >= 0 and self._libc is not None

    def sync_watches(self, root_paths: List[str]):
        """Ensure root directories and their subdirectories are watched via inotify, pruning stale watches."""
        if not self.available:
            return
        desired: set = set()
        for root in root_paths:
            if not root or not os.path.isdir(root):
                continue
            for dirpath, _dirnames, _ in os.walk(root):
                desired.add(dirpath)
                if len(desired) >= self.max_watches:
                    break

        # Remove watches for deleted or unconfigured directories
        for stale in list(self._watched_paths.keys()):
            if stale not in desired:
                wd = self._watched_paths.pop(stale, -1)
                if wd >= 0:
                    try:
                        self._libc.inotify_rm_watch(self._fd, wd)
                    except Exception:
                        pass

        for dirpath in desired:
            if len(self._watched_paths) >= self.max_watches:
                break
            if dirpath not in self._watched_paths:
                try:
                    wd = self._libc.inotify_add_watch(self._fd, os.fsencode(dirpath), _WATCH_MASK)
                    if wd >= 0:
                        self._watched_paths[dirpath] = wd
                except Exception:
                    pass

    def start(self):
        if not self.available or self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="LocalSyncInotify")
        self._thread.start()

    def _loop(self):
        while self._running and self._fd >= 0:
            try:
                ready, _, _ = select.select([self._fd], [], [], 0.5)
                if ready and self._running:
                    try:
                        data = os.read(self._fd, 4096)
                    except BlockingIOError:
                        data = b""
                    if data:
                        self.on_change_event.set()
            except OSError:
                if not self._running:
                    break
                time.sleep(0.5)
            except Exception:
                time.sleep(0.5)

    def stop(self):
        self._running = False
        t = getattr(self, "_thread", None)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1


class LocalSyncWorker(threading.Thread):
    """Background worker that synchronizes all enabled local_sync_rules for an account (real-time inotify + polling)."""

    def __init__(
        self,
        db: MetadataDB,
        api: DriveAPI,
        account_id: str,
        config: Optional[Dict[str, Any]] = None,
        scan_interval_sec: int = 20,
    ):
        super().__init__(daemon=True, name=f"LocalSync-{account_id[:8]}")
        self.db = db
        self.api = api
        self.account_id = account_id
        self.config = config or {}
        self.scan_interval = scan_interval_sec
        self.ignore_engine = IgnoreRulesEngine()
        self.conflict_resolver = ConflictResolver(self.config)
        self.running = True
        self.paused = False
        # Track known local files per rule_id to detect deletions safely: {rule_id: {rel_path: item_id}}
        self._known_files: Dict[int, Dict[str, str]] = {}
        self._dirty_event = threading.Event()
        self._inotify = LinuxInotifyWatcher(self._dirty_event)

    def stop(self):
        self.running = False
        self._dirty_event.set()
        self._inotify.stop()

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False
        self._dirty_event.set()

    def run(self):
        self._inotify.start()
        while self.running:
            try:
                if not self.paused:
                    rules = self.db.get_local_sync_rules(account_id=self.account_id, enabled_only=True)
                    if rules and self._inotify.available:
                        self._inotify.sync_watches([r["local_path"] for r in rules])
                    self.sync_all_rules()
            except Exception as e:
                print(f"[LocalSync] Erro no ciclo de sincronização local ({self.account_id}): {e}")
            # Wait for real-time inotify event OR periodic cloud scan interval
            triggered = self._dirty_event.wait(timeout=self.scan_interval)
            if triggered:
                self._dirty_event.clear()
                # Short 0.5s debounce to coalesce rapid editor saves
                time.sleep(0.5)

    def sync_all_rules(self):
        rules = self.db.get_local_sync_rules(account_id=self.account_id, enabled_only=True)
        for rule in rules:
            if not self.running or self.paused:
                break
            self.sync_rule(rule)

    def _is_root_safe(self, rule: Dict[str, Any]) -> bool:
        """
        Guard against external HD disconnection or accidentally empty root folder.
        Prevents catastrophic mass deletions in the cloud.
        """
        local_root = rule["local_path"]
        if not os.path.isdir(local_root):
            print(f"[LocalSync] Pasta local ausente/desconectada (proteção ativa): {local_root}")
            return False

        last_count = rule.get("last_item_count") or 0
        try:
            entries = [e for e in os.listdir(local_root) if not self.ignore_engine.is_ignored(e)]
        except OSError:
            return False

        if last_count > 0 and len(entries) == 0:
            if self.conflict_resolver.missing_file_behavior != "DELETE":
                print(
                    f"[LocalSync] Proteção de pasta vazia ativada para '{local_root}' "
                    f"(tinha {last_count} itens). Deleção na nuvem bloqueada."
                )
                return False
        return True

    def sync_rule(self, rule: Dict[str, Any]) -> Dict[str, int]:
        """Execute one full safe synchronization pass for a single local_sync_rule."""
        stats = {"uploaded": 0, "downloaded": 0, "matched": 0, "conflicts": 0, "trashed": 0, "skipped_ignored": 0}
        if not self._is_root_safe(rule):
            return stats

        rule_id = rule["id"]
        local_root = rule["local_path"]
        cloud_folder_id = rule.get("cloud_folder_id") or "root"
        mode = (rule.get("sync_mode") or "TWO_WAY").upper()
        export_mode = (rule.get("export_mode") or self.config.get("docs_export_mode") or "OPEN_DOCUMENT").upper()

        # 1. Index remote children of cloud_folder_id
        remote_children = self.db.get_children(cloud_folder_id, account_id=self.account_id)
        remote_by_name = {c["name"]: c for c in remote_children if not c.get("is_directory")}

        # 2. Scan local directory (top-level + recursive folders)
        local_files: Dict[str, str] = {}
        for dirpath, dirnames, filenames in os.walk(local_root):
            rel_dir = os.path.relpath(dirpath, local_root)
            rel_dir = "" if rel_dir == "." else rel_dir.replace("\\", "/")

            # Prune ignored directories in-place
            kept_dirs = []
            for d in dirnames:
                d_rel = f"{rel_dir}/{d}" if rel_dir else d
                if self.ignore_engine.is_ignored(d_rel, is_dir=True):
                    stats["skipped_ignored"] += 1
                else:
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in filenames:
                f_rel = f"{rel_dir}/{fname}" if rel_dir else fname
                if self.ignore_engine.is_ignored(f_rel, is_dir=False):
                    stats["skipped_ignored"] += 1
                    continue
                local_files[f_rel] = os.path.join(dirpath, fname)

        # Track filenames managed by offline Google Docs export so TWO_WAY doesn't re-upload them as duplicates
        exported_doc_names = set()
        if export_mode != "LINK":
            from core.docs_converter import get_export_target
            for _fn, _ritem in remote_by_name.items():
                _t = get_export_target(_ritem.get("mime_type", ""), mode=export_mode)
                if _t:
                    _ext = _t[1]
                    _base = _ritem.get("name", "")
                    if _base:
                        exported_doc_names.add(_base if _base.endswith(_ext) else f"{_base}{_ext}")

        # 3. Local -> Cloud pass (TWO_WAY and UPLOAD_ONLY)
        if mode in ("TWO_WAY", "UPLOAD_ONLY"):
            for rel_path, full_local in local_files.items():
                if rel_path in exported_doc_names:
                    continue
                if "/" in rel_path:
                    # Subfolder files: ensure parent cloud folder exists
                    parent_cloud_id = self._ensure_cloud_subpath(cloud_folder_id, os.path.dirname(rel_path))
                    if not parent_cloud_id:
                        continue
                    fname = os.path.basename(rel_path)
                    siblings = {c["name"]: c for c in self.db.get_children(parent_cloud_id, account_id=self.account_id) if not c.get("is_directory")}
                    remote_item = siblings.get(fname)
                else:
                    parent_cloud_id = cloud_folder_id
                    fname = rel_path
                    remote_item = remote_by_name.get(fname)

                local_md5 = compute_file_md5(full_local)
                if not local_md5:
                    continue

                if remote_item:
                    remote_md5 = remote_item.get("md5_checksum") or ""
                    # File Matching: identical MD5 -> already in sync, zero upload!
                    if remote_md5 and remote_md5 == local_md5:
                        stats["matched"] += 1
                        continue

                    # Divergent content -> check mtime & conflict policy
                    local_mtime = int(os.path.getmtime(full_local))
                    remote_mtime = int(remote_item.get("modified_time") or 0)

                    if mode == "UPLOAD_ONLY" or local_mtime > remote_mtime + 2:
                        action, ctype = self.conflict_resolver.resolve_upload_conflict(
                            full_local, remote_item, {"md5Checksum": remote_md5, "trashed": False}
                        )
                        if action == "KEEP_BOTH":
                            cname = make_conflict_copy_name(fname)
                            uploaded = self.api.upload_new_file(full_local, cname, parent_cloud_id)
                            if uploaded and uploaded.get("id"):
                                stats["conflicts"] += 1
                                self.db.log_activity(self.account_id, "CONFLICT", uploaded["id"], cname, f"LocalSync {ctype} -> KEEP_BOTH")
                        elif action == "PROCEED_UPLOAD":
                            updated = self.api.update_file_content(remote_item["id"], full_local)
                            if updated:
                                stats["uploaded"] += 1
                                new_md5 = updated.get("md5Checksum") or local_md5
                                try:
                                    with self.db._get_connection() as conn:
                                        conn.execute(
                                            "UPDATE items SET md5_checksum = ?, size = ?, modified_time = ?, sync_status = 'synced' WHERE id = ?",
                                            (new_md5, os.path.getsize(full_local), int(os.path.getmtime(full_local)), remote_item["id"]),
                                        )
                                        conn.commit()
                                except Exception:
                                    pass
                                self.db.log_activity(self.account_id, "EDIT", remote_item["id"], fname, "LocalSync atualizado")
                        elif action == "DEFER_ASK":
                            stats["conflicts"] += 1
                            self.db.record_conflict(
                                self.account_id, remote_item["id"], ctype or "LOCAL_EDIT_CLOUD_EDIT",
                                local_path=full_local, cloud_name=fname, local_md5=local_md5, cloud_md5=remote_md5,
                            )
                else:
                    # New local file -> upload to cloud
                    uploaded = self.api.upload_new_file(full_local, fname, parent_cloud_id)
                    if uploaded and uploaded.get("id"):
                        stats["uploaded"] += 1
                        self.db.upsert_item({
                            "id": uploaded["id"],
                            "account_id": self.account_id,
                            "name": uploaded.get("name", fname),
                            "parent_id": parent_cloud_id,
                            "mime_type": uploaded.get("mimeType", "application/octet-stream"),
                            "size": os.path.getsize(full_local),
                            "md5_checksum": uploaded.get("md5Checksum") or local_md5,
                            "is_directory": 0,
                            "modified_time": int(os.path.getmtime(full_local)),
                            "created_time": int(time.time()),
                            "sync_status": "synced",
                        })
                        self.db.log_activity(self.account_id, "UPLOAD", uploaded["id"], fname, f"LocalSync ({mode})")

        # 4. Cloud -> Local pass (TWO_WAY and DOWNLOAD_ONLY)
        if mode in ("TWO_WAY", "DOWNLOAD_ONLY"):
            for fname, ritem in remote_by_name.items():
                if self.ignore_engine.is_ignored(fname, is_dir=False):
                    stats["skipped_ignored"] += 1
                    continue
                if is_google_workspace_doc(ritem.get("mime_type", "")):
                    if export_mode != "LINK":
                        from core.docs_converter import get_export_target
                        tgt = get_export_target(ritem.get("mime_type", ""), mode=export_mode)
                        if tgt:
                            ext = tgt[1]
                            safe_n = (ritem.get("name") or ritem["id"]).replace("/", "／").replace("\x00", "")
                            exp_file = os.path.join(local_root, safe_n if safe_n.endswith(ext) else f"{safe_n}{ext}")
                            remote_mtime = int(ritem.get("modified_time") or 0)
                            if os.path.exists(exp_file) and int(os.path.getmtime(exp_file)) >= remote_mtime:
                                stats["matched"] += 1
                                continue
                        exported = export_document_offline(self.api, ritem, local_root, mode=export_mode)
                        if exported:
                            stats["downloaded"] += 1
                    continue

                dest_path = os.path.join(local_root, fname.replace("/", "／"))
                remote_md5 = ritem.get("md5_checksum") or ""
                if os.path.exists(dest_path):
                    if remote_md5 and compute_file_md5(dest_path) == remote_md5:
                        stats["matched"] += 1
                        continue
                    # Only overwrite locally if cloud is newer (or DOWNLOAD_ONLY)
                    local_mtime = int(os.path.getmtime(dest_path))
                    remote_mtime = int(ritem.get("modified_time") or 0)
                    if mode == "TWO_WAY" and local_mtime >= remote_mtime:
                        continue

                if self.api.download_full_file(ritem["id"], dest_path):
                    stats["downloaded"] += 1
                    self.db.log_activity(self.account_id, "DOWNLOAD", ritem["id"], fname, f"LocalSync ({mode})")

            # Handle remote deletions safely: move disappeared remote files to OS Trash
            prev_known = self._known_files.get(rule_id, {})
            for old_rel, old_id in list(prev_known.items()):
                if old_rel in local_files:
                    item_now = self.db.get_item(old_id)
                    if item_now and item_now.get("is_trashed"):
                        if move_to_os_trash(local_files[old_rel]):
                            stats["trashed"] += 1
                            self.db.log_activity(self.account_id, "DELETE", old_id, old_rel, "Movido para Lixeira local (apagado na nuvem)")

        # Record current state for next pass
        current_map = {}
        for fname, ritem in remote_by_name.items():
            if fname in local_files:
                current_map[fname] = ritem["id"]
        self._known_files[rule_id] = current_map
        self.db.update_local_sync_rule_count(rule_id, len(local_files))
        return stats

    def _ensure_cloud_subpath(self, root_cloud_id: str, rel_dir: str) -> str:
        """Ensure nested subfolders exist in Google Drive, returning the leaf folder ID."""
        curr_parent = root_cloud_id
        for part in [p for p in rel_dir.replace("\\", "/").split("/") if p and p != "."]:
            existing = self.db.get_item_by_path(curr_parent, part, account_id=self.account_id)
            if existing and existing.get("is_directory"):
                curr_parent = existing["id"]
            else:
                created = self.api.create_folder(part, parent_id=curr_parent)
                if created and created.get("id"):
                    parent_for_new = curr_parent
                    curr_parent = created["id"]
                    self.db.upsert_item({
                        "id": curr_parent,
                        "account_id": self.account_id,
                        "name": part,
                        "parent_id": parent_for_new,
                        "mime_type": "application/vnd.google-apps.folder",
                        "is_directory": 1,
                        "size": 0,
                        "modified_time": int(time.time()),
                        "created_time": int(time.time()),
                        "sync_status": "synced",
                    })
                else:
                    return None
        return curr_parent
