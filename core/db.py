"""
Google Drive for Linux - SQLite Metadata & Sync State Database
Replicates the architecture found in Google Drive's internal metadata_sqlite_db.
"""
import atexit
import queue
import sqlite3
import contextlib
import threading
import time
import os
import weakref
from typing import Optional, List, Dict, Any
from core.config import METADATA_DB_PATH, ensure_directories


_ALL_DB_INSTANCES: List[weakref.ref] = []
_ALL_DB_LOCK = threading.Lock()
_UNSET = object()


def _close_all_tracked_dbs():
    with _ALL_DB_LOCK:
        for ref in list(_ALL_DB_INSTANCES):
            db = ref()
            if db is not None:
                try:
                    db.close_all()
                except Exception:
                    pass
        _ALL_DB_INSTANCES.clear()


atexit.register(_close_all_tracked_dbs)


class MetadataDB:
    MAX_THREAD_CONNS = 12
    MAX_SHARED_POOL_CONNS = 8

    def __init__(self, db_path: str = METADATA_DB_PATH):
        ensure_directories()
        self.db_path = db_path
        self._local = threading.local()
        self._tracked_conns: Dict[int, sqlite3.Connection] = {}
        self._tracked_last_used: Dict[int, float] = {}
        self._tracked_in_use: Dict[int, int] = {}
        self._tracked_lock = threading.Lock()
        self._shared_pool: queue.LifoQueue = queue.LifoQueue(maxsize=self.MAX_SHARED_POOL_CONNS)
        with _ALL_DB_LOCK:
            _ALL_DB_INSTANCES.append(weakref.ref(self))
        self._init_db()

    def _open_new_conn(self, check_same_thread: bool = True) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=check_same_thread)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-4000;")
        return conn

    def _prune_dead_thread_conns(self):
        """Close and remove tracked SQLite connections for exited threads and enforce LRU cap."""
        alive_ids = {
            t.ident for t in threading.enumerate()
            if t.ident is not None and not isinstance(t, threading._DummyThread)
        }
        with self._tracked_lock:
            dead_ids = [
                tid for tid in list(self._tracked_conns.keys())
                if tid not in alive_ids and self._tracked_in_use.get(tid, 0) <= 0
            ]
            for tid in dead_ids:
                c = self._tracked_conns.pop(tid, None)
                self._tracked_last_used.pop(tid, None)
                self._tracked_in_use.pop(tid, None)
                if c is not None:
                    try:
                        c.close()
                    except Exception:
                        pass

            # Enforce hard upper bound on idle connections via LRU eviction
            if len(self._tracked_conns) > self.MAX_THREAD_CONNS:
                idle_tids = sorted(
                    (tid for tid in self._tracked_conns if self._tracked_in_use.get(tid, 0) <= 0),
                    key=lambda tid: self._tracked_last_used.get(tid, 0.0),
                )
                excess = len(self._tracked_conns) - self.MAX_THREAD_CONNS
                for tid in idle_tids[:excess]:
                    c = self._tracked_conns.pop(tid, None)
                    self._tracked_last_used.pop(tid, None)
                    self._tracked_in_use.pop(tid, None)
                    if c is not None:
                        try:
                            c.close()
                        except Exception:
                            pass

    def _get_thread_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        tid = threading.get_ident()
        if conn is not None:
            try:
                conn.in_transaction
                with self._tracked_lock:
                    if tid in self._tracked_conns and self._tracked_conns[tid] is conn:
                        self._tracked_last_used[tid] = time.monotonic()
                        return conn
            except sqlite3.ProgrammingError:
                pass
            self._local.conn = None

        if len(self._tracked_conns) >= self.MAX_THREAD_CONNS:
            self._prune_dead_thread_conns()

        conn = self._open_new_conn(check_same_thread=True)
        self._local.conn = conn
        with self._tracked_lock:
            old_conn = self._tracked_conns.get(tid)
            if old_conn is not None and old_conn is not conn:
                try:
                    old_conn.close()
                except Exception:
                    pass
            self._tracked_conns[tid] = conn
            self._tracked_last_used[tid] = time.monotonic()
        return conn

    def _checkout_shared_conn(self) -> sqlite3.Connection:
        """Borrow a pooled SQLite connection for C/libfuse _DummyThread workers (prevents FD/RAM leaks)."""
        while True:
            try:
                conn = self._shared_pool.get_nowait()
            except queue.Empty:
                return self._open_new_conn(check_same_thread=False)
            try:
                conn.in_transaction
                return conn
            except sqlite3.ProgrammingError:
                continue

    def _return_shared_conn(self, conn: sqlite3.Connection):
        try:
            self._shared_pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def close_thread_connection(self):
        conn = getattr(self._local, "conn", None)
        tid = threading.get_ident()
        with self._tracked_lock:
            tracked = self._tracked_conns.pop(tid, None)
            self._tracked_last_used.pop(tid, None)
            self._tracked_in_use.pop(tid, None)
        for c in {conn, tracked}:
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        self._local.conn = None

    def close_all(self):
        with self._tracked_lock:
            for conn in list(self._tracked_conns.values()):
                try:
                    conn.close()
                except Exception:
                    pass
            self._tracked_conns.clear()
            self._tracked_last_used.clear()
            self._tracked_in_use.clear()
        while True:
            try:
                c = self._shared_pool.get_nowait()
                try:
                    c.close()
                except Exception:
                    pass
            except queue.Empty:
                break
        self._local.conn = None

    def __del__(self):
        try:
            self.close_all()
        except Exception:
            pass

    @contextlib.contextmanager
    def _get_connection(self):
        # C-level pthreads (e.g. libfuse workers) appear as _DummyThread and are never removed
        # from threading._active on exit; use the bounded shared pool so FDs/RAM never leak.
        if isinstance(threading.current_thread(), threading._DummyThread):
            depth = getattr(self._local, "shared_depth", 0)
            if depth > 0 and getattr(self._local, "shared_conn", None) is not None:
                conn = self._local.shared_conn
                self._local.shared_depth = depth + 1
                try:
                    yield conn
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
                finally:
                    self._local.shared_depth = depth
                return

            conn = self._checkout_shared_conn()
            self._local.shared_conn = conn
            self._local.shared_depth = 1
            try:
                yield conn
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                self._local.shared_depth = 0
                self._local.shared_conn = None
                self._return_shared_conn(conn)
            return

        tid = threading.get_ident()
        conn = self._get_thread_conn()
        with self._tracked_lock:
            self._tracked_in_use[tid] = self._tracked_in_use.get(tid, 0) + 1
        try:
            yield conn
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            with self._tracked_lock:
                cur = self._tracked_in_use.get(tid, 1) - 1
                if cur <= 0:
                    self._tracked_in_use.pop(tid, None)
                else:
                    self._tracked_in_use[tid] = cur
                self._tracked_last_used[tid] = time.monotonic()

    def _init_db(self):
        with self._get_connection() as conn:
            cursor = conn.cursor()
            
            # Accounts Table
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                display_name TEXT,
                photo_url TEXT,
                storage_total INTEGER DEFAULT 0,
                storage_used INTEGER DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                auth_data TEXT,
                last_sync INTEGER DEFAULT 0
            );
            """)

            # Items (Files and Folders) Table
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                name TEXT NOT NULL,
                parent_id TEXT,
                mime_type TEXT,
                is_directory INTEGER DEFAULT 0,
                size INTEGER DEFAULT 0,
                md5_checksum TEXT,
                modified_time INTEGER,
                created_time INTEGER,
                is_pinned INTEGER DEFAULT 0,
                is_trashed INTEGER DEFAULT 0,
                sync_status TEXT DEFAULT 'online_only',
                local_cache_path TEXT,
                version INTEGER DEFAULT 1,
                FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
            );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_parent ON items(parent_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_account ON items(account_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_name ON items(parent_id, name);")

            # Operations / Pending Sync Queue
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS operations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id TEXT,
                account_id TEXT NOT NULL,
                op_type TEXT NOT NULL,
                source_path TEXT,
                target_path TEXT,
                status TEXT DEFAULT 'pending',
                bytes_transferred INTEGER DEFAULT 0,
                total_bytes INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                error_message TEXT,
                created_at INTEGER,
                updated_at INTEGER
            );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_ops_status ON operations(status);")

            # Cache Chunks / Blocks for Sparse Hydration
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS cache_blocks (
                item_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                offset INTEGER NOT NULL,
                length INTEGER NOT NULL,
                cached_at INTEGER NOT NULL,
                last_access INTEGER NOT NULL,
                is_dirty INTEGER DEFAULT 0,
                PRIMARY KEY (item_id, chunk_index),
                FOREIGN KEY (item_id) REFERENCES items(id) ON DELETE CASCADE
            );
            """)

            # Incremental Delta Sync Tokens (Drive API v3 changes.list)
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS sync_tokens (
                account_id TEXT PRIMARY KEY,
                changes_page_token TEXT,
                initial_scan_complete INTEGER DEFAULT 0,
                updated_at INTEGER DEFAULT 0
            );
            """)

            # Unresolved / Historical Sync Conflicts
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS conflicts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                item_id TEXT,
                conflict_type TEXT NOT NULL,
                local_path TEXT,
                cloud_name TEXT,
                local_md5 TEXT,
                cloud_md5 TEXT,
                resolution TEXT DEFAULT 'pending',
                created_at INTEGER,
                resolved_at INTEGER
            );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_conflicts_status ON conflicts(account_id, resolution);")

            # Structured Activity Feed Log
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                action_type TEXT NOT NULL,
                item_id TEXT,
                item_name TEXT,
                details TEXT,
                created_at INTEGER NOT NULL
            );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_log(created_at DESC);")

            # Hybrid Local Selective Sync Rules (2-way / 1-way upload / 1-way download)
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS local_sync_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                local_path TEXT NOT NULL UNIQUE,
                cloud_folder_id TEXT NOT NULL DEFAULT 'root',
                sync_mode TEXT NOT NULL DEFAULT 'TWO_WAY',
                export_mode TEXT NOT NULL DEFAULT 'LINK',
                enabled INTEGER DEFAULT 1,
                last_item_count INTEGER DEFAULT 0,
                created_at INTEGER,
                updated_at INTEGER
            );
            """)

            # Shared Drives (Team Drives) Table
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS shared_drives (
                id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                name TEXT NOT NULL,
                color_rgb TEXT DEFAULT '',
                background_image_link TEXT DEFAULT '',
                created_time INTEGER DEFAULT 0,
                is_hidden INTEGER DEFAULT 0,
                capabilities_json TEXT DEFAULT '{}',
                updated_at INTEGER DEFAULT 0,
                FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
            );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_shared_drives_account ON shared_drives(account_id);")

            # Safe non-destructive schema migrations for existing DBs
            existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(items)").fetchall()}
            for col_name, col_def in (
                ("is_shared", "INTEGER DEFAULT 0"),
                ("shared_with_me", "INTEGER DEFAULT 0"),
                ("owned_by_me", "INTEGER DEFAULT 1"),
                ("sharing_user", "TEXT DEFAULT ''"),
                ("owner_name", "TEXT DEFAULT ''"),
                ("can_edit", "INTEGER DEFAULT 1"),
                ("can_add_children", "INTEGER DEFAULT 1"),
                ("can_trash", "INTEGER DEFAULT 1"),
                ("can_rename", "INTEGER DEFAULT 1"),
                ("can_share", "INTEGER DEFAULT 1"),
                ("shortcut_target_id", "TEXT DEFAULT ''"),
                ("shortcut_target_mime", "TEXT DEFAULT ''"),
                ("web_view_link", "TEXT DEFAULT ''"),
                ("drive_id", "TEXT DEFAULT ''"),
                ("is_starred", "INTEGER DEFAULT 0"),
                ("thumbnail_link", "TEXT DEFAULT ''"),
            ):
                if col_name not in existing_cols:
                    cursor.execute(f"ALTER TABLE items ADD COLUMN {col_name} {col_def};")

            cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_shared_with_me ON items(account_id, shared_with_me, is_trashed);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_drive_id ON items(account_id, drive_id, is_trashed);")

            # Safe migration on operations table for persistent resumable upload sessions
            existing_op_cols = {row[1] for row in cursor.execute("PRAGMA table_info(operations)").fetchall()}
            if "session_url" not in existing_op_cols:
                cursor.execute("ALTER TABLE operations ADD COLUMN session_url TEXT DEFAULT '';")

            conn.commit()

    # --- Item CRUD ---
    def upsert_item(self, item_data: Dict[str, Any]):
        self.upsert_items_batch([item_data])

    def upsert_items_batch(self, items_list: List[Dict[str, Any]]):
        if not items_list:
            return
        now = int(time.time())
        defaults = {
            "account_id": "",
            "mime_type": "",
            "is_directory": 0,
            "size": 0,
            "md5_checksum": "",
            "modified_time": now,
            "created_time": now,
            "is_pinned": 0,
            "is_trashed": 0,
            "sync_status": "online_only",
            "local_cache_path": None,
            "is_shared": 0,
            "shared_with_me": 0,
            "owned_by_me": 1,
            "sharing_user": "",
            "owner_name": "",
            "can_edit": 1,
            "can_add_children": 1,
            "can_trash": 1,
            "can_rename": 1,
            "can_share": 1,
            "shortcut_target_id": "",
            "shortcut_target_mime": "",
            "web_view_link": "",
            "drive_id": "",
            "is_starred": 0,
            "thumbnail_link": "",
        }
        batch = []
        for item_data in items_list:
            params = defaults.copy()
            params.update(item_data)
            batch.append(params)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.executemany("""
            INSERT INTO items (
                id, account_id, name, parent_id, mime_type, is_directory,
                size, md5_checksum, modified_time, created_time,
                is_pinned, is_trashed, sync_status, local_cache_path,
                is_shared, shared_with_me, owned_by_me, sharing_user, owner_name,
                can_edit, can_add_children, can_trash, can_rename, can_share,
                shortcut_target_id, shortcut_target_mime, web_view_link,
                drive_id, is_starred, thumbnail_link
            ) VALUES (
                :id, :account_id, :name, :parent_id, :mime_type, :is_directory,
                :size, :md5_checksum, :modified_time, :created_time,
                :is_pinned, :is_trashed, :sync_status, :local_cache_path,
                :is_shared, :shared_with_me, :owned_by_me, :sharing_user, :owner_name,
                :can_edit, :can_add_children, :can_trash, :can_rename, :can_share,
                :shortcut_target_id, :shortcut_target_mime, :web_view_link,
                :drive_id, :is_starred, :thumbnail_link
            )
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                parent_id=excluded.parent_id,
                mime_type=excluded.mime_type,
                is_directory=excluded.is_directory,
                size=excluded.size,
                md5_checksum=excluded.md5_checksum,
                modified_time=excluded.modified_time,
                is_pinned=MAX(items.is_pinned, excluded.is_pinned),
                is_trashed=excluded.is_trashed,
                is_shared=MAX(items.is_shared, excluded.is_shared),
                shared_with_me=MAX(items.shared_with_me, excluded.shared_with_me),
                owned_by_me=excluded.owned_by_me,
                sharing_user=CASE WHEN excluded.sharing_user != '' THEN excluded.sharing_user ELSE items.sharing_user END,
                owner_name=CASE WHEN excluded.owner_name != '' THEN excluded.owner_name ELSE items.owner_name END,
                can_edit=excluded.can_edit,
                can_add_children=excluded.can_add_children,
                can_trash=excluded.can_trash,
                can_rename=excluded.can_rename,
                can_share=excluded.can_share,
                shortcut_target_id=CASE WHEN excluded.shortcut_target_id != '' THEN excluded.shortcut_target_id ELSE items.shortcut_target_id END,
                shortcut_target_mime=CASE WHEN excluded.shortcut_target_mime != '' THEN excluded.shortcut_target_mime ELSE items.shortcut_target_mime END,
                web_view_link=CASE WHEN excluded.web_view_link != '' THEN excluded.web_view_link ELSE items.web_view_link END,
                drive_id=CASE WHEN excluded.drive_id != '' THEN excluded.drive_id ELSE items.drive_id END,
                is_starred=excluded.is_starred,
                thumbnail_link=CASE WHEN excluded.thumbnail_link != '' THEN excluded.thumbnail_link ELSE items.thumbnail_link END,
                sync_status=CASE WHEN items.is_pinned=1 THEN 'pinned' ELSE excluded.sync_status END,
                local_cache_path=coalesce(items.local_cache_path, excluded.local_cache_path);
            """, batch)
            conn.commit()

    def get_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM items WHERE id = ?", (item_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_item_by_path(self, parent_id: str, name: str, account_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            names_to_try = [name]
            if "／" in name:
                names_to_try.append(name.replace("／", "/"))
            if "/" in name:
                names_to_try.append(name.replace("/", "／"))

            for try_name in names_to_try:
                if account_id:
                    cursor.execute(
                        "SELECT * FROM items WHERE parent_id = ? AND name = ? AND account_id = ? AND is_trashed = 0",
                        (parent_id, try_name, account_id)
                    )
                else:
                    cursor.execute("SELECT * FROM items WHERE parent_id = ? AND name = ? AND is_trashed = 0", (parent_id, try_name))
                row = cursor.fetchone()
                if row:
                    return dict(row)
            return None

    def get_children(self, parent_id: str, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if account_id:
                cursor.execute(
                    "SELECT * FROM items WHERE parent_id = ? AND account_id = ? AND is_trashed = 0 ORDER BY is_directory DESC, name ASC",
                    (parent_id, account_id)
                )
            else:
                cursor.execute("SELECT * FROM items WHERE parent_id = ? AND is_trashed = 0 ORDER BY is_directory DESC, name ASC", (parent_id,))
            return [dict(row) for row in cursor.fetchall()]

    def get_sync_stats(self, account_id: Optional[str] = None) -> Dict[str, int]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if account_id:
                cursor.execute("""
                    SELECT
                        COUNT(*),
                        COALESCE(SUM(CASE WHEN is_directory = 0 THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN is_directory = 1 THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(size), 0)
                    FROM items
                    WHERE is_trashed = 0 AND account_id = ?
                """, (account_id,))
            else:
                cursor.execute("""
                    SELECT
                        COUNT(*),
                        COALESCE(SUM(CASE WHEN is_directory = 0 THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN is_directory = 1 THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(size), 0)
                    FROM items
                    WHERE is_trashed = 0
                """)
            row = cursor.fetchone()
            total_items = row[0] if row else 0
            total_files = row[1] if row else 0
            total_dirs = row[2] if row else 0
            indexed_bytes = row[3] if row else 0
            if account_id:
                cursor.execute("SELECT COUNT(*) FROM operations WHERE status IN ('pending', 'running') AND account_id = ?", (account_id,))
            else:
                cursor.execute("SELECT COUNT(*) FROM operations WHERE status IN ('pending', 'running')")
            op_row = cursor.fetchone()
            pending_ops = op_row[0] if op_row else 0
            return {
                "total_items": total_items,
                "total_files": total_files,
                "total_dirs": total_dirs,
                "indexed_bytes": indexed_bytes,
                "pending_ops": pending_ops,
            }

    def get_relative_path(self, item_id: str) -> str:
        """Reconstruct the relative path of an item inside its account mount (My Drive, Shared with Me, or Shared Drives)."""
        parts = []
        visited = set()
        curr_id = item_id
        last_row = None
        with self._get_connection() as conn:
            cursor = conn.cursor()
            while curr_id and curr_id != "root" and curr_id not in visited and len(parts) < 30:
                if curr_id == "__shared__":
                    parts.append("Compartilhados comigo")
                    break
                visited.add(curr_id)
                cursor.execute(
                    "SELECT name, parent_id, is_directory, mime_type, shared_with_me, is_shared, owned_by_me, drive_id, shortcut_target_mime "
                    "FROM items WHERE id = ?",
                    (curr_id,),
                )
                row = cursor.fetchone()
                if not row:
                    # Check if curr_id is a Shared Drive root
                    drow = cursor.execute("SELECT name FROM shared_drives WHERE id = ?", (curr_id,)).fetchone()
                    if drow:
                        parts.append(drow["name"].replace("/", "／"))
                        parts.append("Drives compartilhados")
                    elif last_row is not None:
                        if last_row["drive_id"]:
                            drow2 = cursor.execute("SELECT name FROM shared_drives WHERE id = ?", (last_row["drive_id"],)).fetchone()
                            if drow2:
                                parts.append(drow2["name"].replace("/", "／"))
                                parts.append("Drives compartilhados")
                        elif last_row["shared_with_me"] or (last_row["is_shared"] and not last_row["owned_by_me"]):
                            parts.append("Compartilhados comigo")
                    break
                last_row = row
                name = row["name"]
                if not parts:
                    mime = row["mime_type"] or ""
                    if mime == "application/vnd.google-apps.shortcut":
                        mime = row["shortcut_target_mime"] or ""
                    if not row["is_directory"] and mime.startswith("application/vnd.google-apps.") and mime != "application/vnd.google-apps.folder":
                        if "spreadsheet" in mime:
                            ext = ".gsheet"
                        elif "presentation" in mime:
                            ext = ".gslides"
                        elif "form" in mime:
                            ext = ".gform"
                        else:
                            ext = ".gdoc"
                        if not name.endswith(ext):
                            name = f"{name}{ext}"
                parts.append(name)
                curr_id = row["parent_id"]
        parts.reverse()
        return "/".join(parts)

    def search_items(self, query: str, limit: int = 80, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Search local metadata catalog by name (across active or all connected accounts) and include relative path."""
        q_clean = (query or "").strip()
        if not q_clean:
            return []
        like_pat = f"%{q_clean}%"
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if account_id:
                cursor.execute("""
                    SELECT id, account_id, name, parent_id, mime_type, is_directory, size, sync_status, modified_time
                    FROM items
                    WHERE is_trashed = 0 AND account_id = ? AND name LIKE ?
                    ORDER BY is_directory DESC, modified_time DESC, name ASC
                    LIMIT ?
                """, (account_id, like_pat, limit))
            else:
                cursor.execute("""
                    SELECT id, account_id, name, parent_id, mime_type, is_directory, size, sync_status, modified_time
                    FROM items
                    WHERE is_trashed = 0 AND name LIKE ?
                    ORDER BY is_directory DESC, modified_time DESC, name ASC
                    LIMIT ?
                """, (like_pat, limit))
            rows = [dict(r) for r in cursor.fetchall()]

        for r in rows:
            r["relative_path"] = self.get_relative_path(r["id"])
        return rows

    def get_recent_items(self, limit: int = 50, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if account_id:
                cursor.execute("""
                    SELECT id, name, mime_type, is_directory, size, sync_status, modified_time
                    FROM items
                    WHERE is_trashed = 0 AND account_id = ?
                    ORDER BY modified_time DESC, is_directory DESC, name ASC
                    LIMIT ?
                """, (account_id, limit))
            else:
                cursor.execute("""
                    SELECT id, name, mime_type, is_directory, size, sync_status, modified_time
                    FROM items
                    WHERE is_trashed = 0
                    ORDER BY modified_time DESC, is_directory DESC, name ASC
                    LIMIT ?
                """, (limit,))
            return [dict(row) for row in cursor.fetchall()]

    def update_sync_status(self, item_id: str, status: str, local_cache_path: Any = _UNSET):
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if local_cache_path is not _UNSET:
                cursor.execute("UPDATE items SET sync_status = ?, local_cache_path = ? WHERE id = ?", (status, local_cache_path, item_id))
            else:
                cursor.execute("UPDATE items SET sync_status = ? WHERE id = ?", (status, item_id))
            conn.commit()

    def set_pinned(self, item_id: str, is_pinned: bool):
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE items SET is_pinned = ?, sync_status = ? WHERE id = ?", (1 if is_pinned else 0, 'pinned' if is_pinned else 'online_only', item_id))
            conn.commit()

    # --- Operations Queue ---
    def queue_operation(self, account_id: str, op_type: str, item_id: Optional[str] = None, source_path: Optional[str] = None, target_path: Optional[str] = None, total_bytes: int = 0) -> int:
        with self._get_connection() as conn:
            now = int(time.time())
            cursor = conn.cursor()
            cursor.execute("""
            INSERT INTO operations (account_id, item_id, op_type, source_path, target_path, status, total_bytes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """, (account_id, item_id, op_type, source_path, target_path, total_bytes, now, now))
            conn.commit()
            return cursor.lastrowid

    def get_pending_operations(self, limit: int = 20, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if account_id:
                cursor.execute("SELECT * FROM operations WHERE status = 'pending' AND account_id = ? ORDER BY id ASC LIMIT ?", (account_id, limit))
            else:
                cursor.execute("SELECT * FROM operations WHERE status = 'pending' ORDER BY id ASC LIMIT ?", (limit,))
            return [dict(row) for row in cursor.fetchall()]

    def update_operation_status(self, op_id: int, status: str, bytes_transferred: int = 0, error_message: Optional[str] = None):
        with self._get_connection() as conn:
            now = int(time.time())
            cursor = conn.cursor()
            cursor.execute("""
            UPDATE operations
            SET status = ?, bytes_transferred = ?, error_message = ?, updated_at = ?
            WHERE id = ?
            """, (status, bytes_transferred, error_message, now, op_id))
            conn.commit()

    def save_operation_session(self, op_id: int, session_url: str, bytes_transferred: int = 0):
        """Persist resumable upload session URL & progress so interrupted uploads survive restarts."""
        with self._get_connection() as conn:
            now = int(time.time())
            conn.execute(
                "UPDATE operations SET session_url = ?, bytes_transferred = ?, updated_at = ? WHERE id = ?",
                (session_url or "", int(bytes_transferred), now, op_id),
            )
            conn.commit()

    def requeue_interrupted_operations(self, account_id: Optional[str] = None):
        """Reset any 'running' operations left over from a crash/restart back to 'pending'."""
        with self._get_connection() as conn:
            if account_id:
                conn.execute(
                    "UPDATE operations SET status = 'pending' WHERE status = 'running' AND account_id = ?",
                    (account_id,),
                )
            else:
                conn.execute("UPDATE operations SET status = 'pending' WHERE status = 'running'")
            conn.commit()

    # --- Accounts ---
    def get_accounts(self) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM accounts WHERE is_active = 1 ORDER BY rowid ASC")
            rows = [dict(row) for row in cursor.fetchall()]
        try:
            from core.config import _read_raw_config
            active_id = _read_raw_config().get("active_account_id")
            if active_id and len(rows) > 1:
                rows.sort(key=lambda r: 0 if r.get("account_id") == active_id else 1)
        except Exception:
            pass
        return rows

    def upsert_account(self, account_data: Dict[str, Any]):
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            INSERT INTO accounts (account_id, email, display_name, photo_url, storage_total, storage_used, is_active, auth_data, last_sync)
            VALUES (:account_id, :email, :display_name, :photo_url, :storage_total, :storage_used, :is_active, :auth_data, :last_sync)
            ON CONFLICT(account_id) DO UPDATE SET
                email=excluded.email,
                display_name=excluded.display_name,
                photo_url=excluded.photo_url,
                storage_total=excluded.storage_total,
                storage_used=excluded.storage_used,
                is_active=excluded.is_active,
                auth_data=excluded.auth_data,
                last_sync=excluded.last_sync;
            """, account_data)
            conn.commit()

    # --- Incremental Delta Sync Tokens ---
    def get_sync_token(self, account_id: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sync_tokens WHERE account_id = ?", (account_id,)
            ).fetchone()
            return dict(row) if row else None

    def save_sync_token(self, account_id: str, page_token: Optional[str], initial_scan_complete: bool = True):
        now = int(time.time())
        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO sync_tokens (account_id, changes_page_token, initial_scan_complete, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    changes_page_token = COALESCE(excluded.changes_page_token, sync_tokens.changes_page_token),
                    initial_scan_complete = MAX(sync_tokens.initial_scan_complete, excluded.initial_scan_complete),
                    updated_at = excluded.updated_at;
            """, (account_id, page_token, 1 if initial_scan_complete else 0, now))
            conn.commit()

    def mark_item_trashed(self, item_id: str, trashed: bool = True):
        with self._get_connection() as conn:
            conn.execute("UPDATE items SET is_trashed = ? WHERE id = ?", (1 if trashed else 0, item_id))
            conn.commit()

    def mark_tree_trashed(self, item_id: str, trashed: bool = True):
        """Mark an item and all its descendant items (if a folder) as trashed/untrashed immediately."""
        flag = 1 if trashed else 0
        with self._get_connection() as conn:
            stack = [item_id]
            visited = set()
            to_update = []
            while stack:
                curr = stack.pop()
                if curr in visited:
                    continue
                visited.add(curr)
                to_update.append((flag, curr))
                rows = conn.execute("SELECT id FROM items WHERE parent_id = ?", (curr,)).fetchall()
                for r in rows:
                    stack.append(r["id"])
            conn.executemany("UPDATE items SET is_trashed = ? WHERE id = ?", to_update)
            conn.commit()

    def delete_synthetic_item(self, item_id: str):
        """Remove a never-uploaded local_* synthetic item and cancel its pending operations."""
        with self._get_connection() as conn:
            conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            conn.execute(
                "UPDATE operations SET status = 'completed', error_message = 'Cancelled local temp item' "
                "WHERE item_id = ? AND status IN ('pending', 'running')",
                (item_id,),
            )
            conn.commit()

    def update_item_name_and_parent(self, item_id: str, new_name: str, new_parent_id: Optional[str] = None):
        """Immediately reflect a local rename/move in SQLite."""
        now = int(time.time())
        with self._get_connection() as conn:
            if new_parent_id is not None:
                conn.execute(
                    "UPDATE items SET name = ?, parent_id = ?, modified_time = ? WHERE id = ?",
                    (new_name, new_parent_id, now, item_id),
                )
            else:
                conn.execute(
                    "UPDATE items SET name = ?, modified_time = ? WHERE id = ?",
                    (new_name, now, item_id),
                )
            conn.commit()

    def update_item_mtime(self, item_id: str, mtime: int):
        with self._get_connection() as conn:
            conn.execute("UPDATE items SET modified_time = ? WHERE id = ?", (int(mtime), item_id))
            conn.commit()

    def update_item_size(self, item_id: str, size: int):
        with self._get_connection() as conn:
            conn.execute("UPDATE items SET size = ?, modified_time = ? WHERE id = ?", (int(size), int(time.time()), item_id))
            conn.commit()

    def cleanup_stale_junk_items(self):
        """Clean up orphaned local_* synthetic trash/lock items and failed local_* operations."""
        with self._get_connection() as conn:
            conn.execute(
                "DELETE FROM items WHERE id LIKE 'local_%' AND ("
                "name LIKE '.Trash-%' OR name LIKE '%.trashinfo%' OR name LIKE '.~lock.%' "
                "OR name LIKE '.fuse_hidden%' OR parent_id IN ("
                "SELECT id FROM items WHERE id LIKE 'local_%' AND (name LIKE '.Trash-%' OR name IN ('info', 'files'))"
                "))"
            )
            conn.execute(
                "UPDATE operations SET status = 'completed', error_message = 'Cleaned stale local op' "
                "WHERE item_id LIKE 'local_%' AND op_type IN ('delete', 'rename') AND status IN ('pending', 'failed')"
            )
            conn.commit()

    def replace_synthetic_id(self, old_id: str, new_id: str):
        """Promote a temporary local_* synthetic ID to its real Google Drive ID."""
        if not old_id or not new_id or old_id == new_id:
            return
        with self._get_connection() as conn:
            conn.execute("UPDATE items SET parent_id = ? WHERE parent_id = ?", (new_id, old_id))
            conn.execute("UPDATE operations SET item_id = ? WHERE item_id = ?", (new_id, old_id))
            conn.execute("UPDATE operations SET target_path = ? WHERE target_path = ?", (new_id, old_id))
            conn.execute("UPDATE operations SET source_path = ? WHERE source_path = ?", (new_id, old_id))
            conn.execute(
                "UPDATE operations SET source_path = REPLACE(source_path, ?, ?) WHERE source_path LIKE 'move:%'",
                (old_id, new_id),
            )
            conn.execute("DELETE FROM items WHERE id = ?", (old_id,))
            conn.commit()

    # --- Offline Pinning Helpers ---
    def get_pinned_items_needing_hydration(self, account_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Return pinned non-directory files that do not yet have a local_cache_path on disk."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM items
                WHERE account_id = ? AND is_pinned = 1 AND is_directory = 0 AND is_trashed = 0
                LIMIT ?
            """, (account_id, limit)).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                lp = d.get("local_cache_path")
                if not lp or not os.path.exists(lp):
                    result.append(d)
            return result

    # --- Shared with Me & Shared Drives ---
    def get_shared_items(self, account_id: str) -> List[Dict[str, Any]]:
        """Return top-level items shared with the user (excluding My Drive items, Shared Drive items, and nested children)."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT i.* FROM items i
                WHERE i.account_id = ?
                  AND i.is_trashed = 0
                  AND (i.drive_id = '' OR i.drive_id IS NULL)
                  AND (
                      i.parent_id = '__shared__'
                      OR (
                          (i.shared_with_me = 1 OR (i.is_shared = 1 AND i.owned_by_me = 0))
                          AND (i.parent_id IS NULL OR i.parent_id = '' OR i.parent_id != 'root')
                          AND NOT EXISTS (
                              SELECT 1 FROM items p
                              WHERE p.id = i.parent_id
                                AND p.account_id = i.account_id
                                AND p.is_trashed = 0
                          )
                      )
                  )
                ORDER BY i.is_directory DESC, i.name ASC
            """, (account_id,)).fetchall()
            return [dict(r) for r in rows]

    def get_shared_item_by_name(self, account_id: str, name: str) -> Optional[Dict[str, Any]]:
        """Resolve a top-level item inside '/Compartilhados comigo' by display name (independent of raw parent_id)."""
        names_to_try = [name]
        if "／" in name:
            names_to_try.append(name.replace("／", "/"))
        if "/" in name:
            names_to_try.append(name.replace("/", "／"))

        with self._get_connection() as conn:
            for try_name in names_to_try:
                row = conn.execute("""
                    SELECT i.* FROM items i
                    WHERE i.account_id = ?
                      AND i.name = ?
                      AND i.is_trashed = 0
                      AND (i.drive_id = '' OR i.drive_id IS NULL)
                      AND (
                          i.parent_id = '__shared__'
                          OR (
                              (i.shared_with_me = 1 OR (i.is_shared = 1 AND i.owned_by_me = 0))
                              AND (i.parent_id IS NULL OR i.parent_id = '' OR i.parent_id != 'root')
                              AND NOT EXISTS (
                                  SELECT 1 FROM items p
                                  WHERE p.id = i.parent_id
                                    AND p.account_id = i.account_id
                                    AND p.is_trashed = 0
                              )
                          )
                      )
                    ORDER BY i.is_directory DESC, i.modified_time DESC
                    LIMIT 1
                """, (account_id, try_name)).fetchone()
                if row:
                    return dict(row)
        return None

    def upsert_shared_drives(self, account_id: str, drives: List[Dict[str, Any]]):
        """Insert or update Shared Drives (Team Drives) for an account."""
        if not drives:
            return
        import json as _json
        now = int(time.time())
        batch = []
        for d in drives:
            caps = d.get("capabilities")
            caps_json = _json.dumps(caps) if isinstance(caps, dict) else (d.get("capabilities_json") or "{}")
            batch.append({
                "id": d["id"],
                "account_id": account_id,
                "name": d.get("name") or d["id"],
                "color_rgb": d.get("colorRgb", d.get("color_rgb", "")),
                "background_image_link": d.get("backgroundImageLink", d.get("background_image_link", "")),
                "created_time": int(d.get("created_time") or 0),
                "is_hidden": 1 if (d.get("hidden") or d.get("is_hidden")) else 0,
                "capabilities_json": caps_json,
                "updated_at": now,
            })
        with self._get_connection() as conn:
            conn.executemany("""
                INSERT INTO shared_drives (
                    id, account_id, name, color_rgb, background_image_link,
                    created_time, is_hidden, capabilities_json, updated_at
                ) VALUES (
                    :id, :account_id, :name, :color_rgb, :background_image_link,
                    :created_time, :is_hidden, :capabilities_json, :updated_at
                )
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    color_rgb=CASE WHEN excluded.color_rgb != '' THEN excluded.color_rgb ELSE shared_drives.color_rgb END,
                    background_image_link=CASE WHEN excluded.background_image_link != '' THEN excluded.background_image_link ELSE shared_drives.background_image_link END,
                    is_hidden=excluded.is_hidden,
                    capabilities_json=CASE WHEN excluded.capabilities_json != '{}' THEN excluded.capabilities_json ELSE shared_drives.capabilities_json END,
                    updated_at=excluded.updated_at;
            """, batch)
            conn.commit()

    def get_shared_drives(self, account_id: str, include_hidden: bool = False) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            if include_hidden:
                rows = conn.execute(
                    "SELECT * FROM shared_drives WHERE account_id = ? ORDER BY name ASC",
                    (account_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM shared_drives WHERE account_id = ? AND is_hidden = 0 ORDER BY name ASC",
                    (account_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_shared_drive(self, drive_id: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM shared_drives WHERE id = ?", (drive_id,)).fetchone()
            return dict(row) if row else None

    def get_shared_drive_by_name(self, account_id: str, name: str) -> Optional[Dict[str, Any]]:
        names_to_try = [name]
        if "／" in name:
            names_to_try.append(name.replace("／", "/"))
        if "/" in name:
            names_to_try.append(name.replace("/", "／"))
        with self._get_connection() as conn:
            for try_name in names_to_try:
                row = conn.execute(
                    "SELECT * FROM shared_drives WHERE account_id = ? AND name = ? AND is_hidden = 0 LIMIT 1",
                    (account_id, try_name),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    # --- Starred & Trashed Views ---
    def get_starred_items(self, account_id: str) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM items
                WHERE account_id = ? AND is_starred = 1 AND is_trashed = 0
                ORDER BY is_directory DESC, name ASC
            """, (account_id,)).fetchall()
            return [dict(r) for r in rows]

    def get_starred_item_by_name(self, account_id: str, name: str) -> Optional[Dict[str, Any]]:
        names_to_try = [name]
        if "／" in name:
            names_to_try.append(name.replace("／", "/"))
        if "/" in name:
            names_to_try.append(name.replace("/", "／"))
        with self._get_connection() as conn:
            for try_name in names_to_try:
                row = conn.execute(
                    "SELECT * FROM items WHERE account_id = ? AND name = ? AND is_starred = 1 AND is_trashed = 0 ORDER BY is_directory DESC LIMIT 1",
                    (account_id, try_name),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def get_trashed_items(self, account_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM items
                WHERE account_id = ? AND is_trashed = 1
                ORDER BY modified_time DESC, name ASC
                LIMIT ?
            """, (account_id, limit)).fetchall()
            return [dict(r) for r in rows]

    def get_trashed_item_by_name(self, account_id: str, name: str) -> Optional[Dict[str, Any]]:
        names_to_try = [name]
        if "／" in name:
            names_to_try.append(name.replace("／", "/"))
        if "/" in name:
            names_to_try.append(name.replace("/", "／"))
        with self._get_connection() as conn:
            for try_name in names_to_try:
                row = conn.execute(
                    "SELECT * FROM items WHERE account_id = ? AND name = ? AND is_trashed = 1 ORDER BY modified_time DESC LIMIT 1",
                    (account_id, try_name),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def set_item_starred(self, item_id: str, starred: bool = True):
        with self._get_connection() as conn:
            conn.execute("UPDATE items SET is_starred = ? WHERE id = ?", (1 if starred else 0, item_id))
            conn.commit()

    # --- Conflicts ---
    def record_conflict(
        self,
        account_id: str,
        item_id: str,
        conflict_type: str,
        local_path: str = "",
        cloud_name: str = "",
        local_md5: str = "",
        cloud_md5: str = "",
        resolution: str = "pending",
    ) -> int:
        now = int(time.time())
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO conflicts (account_id, item_id, conflict_type, local_path, cloud_name, local_md5, cloud_md5, resolution, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (account_id, item_id, conflict_type, local_path, cloud_name, local_md5, cloud_md5, resolution, now))
            conn.commit()
            return cur.lastrowid

    def get_pending_conflicts(self, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            if account_id:
                rows = conn.execute(
                    "SELECT * FROM conflicts WHERE account_id = ? AND resolution = 'pending' ORDER BY created_at DESC",
                    (account_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM conflicts WHERE resolution = 'pending' ORDER BY created_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def resolve_conflict(self, conflict_id: int, resolution: str):
        now = int(time.time())
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE conflicts SET resolution = ?, resolved_at = ? WHERE id = ?",
                (resolution, now, conflict_id),
            )
            conn.commit()

    # --- Structured Activity Feed ---
    def log_activity(self, account_id: str, action_type: str, item_id: str = "", item_name: str = "", details: str = ""):
        now = int(time.time())
        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO activity_log (account_id, action_type, item_id, item_name, details, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (account_id, action_type, item_id, item_name, details, now))
            # Keep activity table bounded to latest 2000 entries
            conn.execute("""
                DELETE FROM activity_log WHERE id NOT IN (
                    SELECT id FROM activity_log ORDER BY id DESC LIMIT 2000
                )
            """)
            conn.commit()

    def get_activity_log(self, account_id: Optional[str] = None, action_type: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        clauses = []
        params = []
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        if action_type:
            clauses.append("action_type = ?")
            params.append(action_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._get_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM activity_log {where} ORDER BY created_at DESC, id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Local Selective Sync Rules ---
    def upsert_local_sync_rule(
        self,
        account_id: str,
        local_path: str,
        cloud_folder_id: str = "root",
        sync_mode: str = "TWO_WAY",
        export_mode: str = "LINK",
        enabled: bool = True,
    ):
        now = int(time.time())
        clean_path = os.path.abspath(os.path.expanduser(local_path))
        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO local_sync_rules (account_id, local_path, cloud_folder_id, sync_mode, export_mode, enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(local_path) DO UPDATE SET
                    account_id = excluded.account_id,
                    cloud_folder_id = excluded.cloud_folder_id,
                    sync_mode = excluded.sync_mode,
                    export_mode = excluded.export_mode,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at;
            """, (account_id, clean_path, cloud_folder_id, sync_mode, export_mode, 1 if enabled else 0, now, now))
            conn.commit()

    def get_local_sync_rules(self, account_id: Optional[str] = None, enabled_only: bool = True) -> List[Dict[str, Any]]:
        clauses = []
        params = []
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._get_connection() as conn:
            rows = conn.execute(f"SELECT * FROM local_sync_rules {where} ORDER BY id ASC", tuple(params)).fetchall()
            return [dict(r) for r in rows]

    def update_local_sync_rule_count(self, rule_id: int, item_count: int):
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE local_sync_rules SET last_item_count = ?, updated_at = ? WHERE id = ?",
                (item_count, int(time.time()), rule_id),
            )
            conn.commit()

    def delete_local_sync_rule(self, local_path: str):
        clean_path = os.path.abspath(os.path.expanduser(local_path))
        with self._get_connection() as conn:
            conn.execute("DELETE FROM local_sync_rules WHERE local_path = ?", (clean_path,))
            conn.commit()
