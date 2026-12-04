"""
Google Drive for Linux - Chunked Sparse Cache Manager
Provides on-demand block hydration, MD5 cache coherence, recursive offline folder pinning,
and throttled LRU cache eviction.
"""
import os
import time
import shutil
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from core.config import CACHE_DIR, ensure_directories
from core.docs_converter import is_google_workspace_doc, export_document_offline


class CacheManager:
    def __init__(self, db, api, chunk_size_mb: int = 16, max_cache_size_gb: int = 10, cache_dir: Optional[str] = None, mem_cache_mb: int = 64):
        ensure_directories()
        self.db = db
        self.api = api
        self.chunk_size = max(1, int(chunk_size_mb)) * 1024 * 1024
        self.max_cache_bytes = max_cache_size_gb * 1024 * 1024 * 1024
        self.cache_dir = cache_dir or CACHE_DIR
        self._last_quota_check = 0.0
        self._quota_lock = threading.Lock()
        self._chunk_locks_guard = threading.Lock()
        self._chunk_locks = {}
        self._item_locks_guard = threading.Lock()
        self._item_locks = {}
        # Hot in-memory LRU chunk buffer (eliminates 32x disk reads + SQLite writes per 4-16 MB chunk during video playback)
        self._mem_cache: OrderedDict = OrderedDict()
        self._mem_cache_bytes = 0
        self._mem_cache_max_bytes = max(8, int(mem_cache_mb)) * 1024 * 1024
        self._mem_cache_lock = threading.Lock()
        self._last_access_written: dict = {}
        self._prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="CachePrefetch")
        self._prefetch_inflight = set()
        self._prefetch_guard = threading.Lock()
        os.makedirs(self.cache_dir, exist_ok=True)

    def _mem_get(self, item_id: str, chunk_index: int) -> Optional[bytes]:
        key = (item_id, chunk_index)
        with self._mem_cache_lock:
            data = self._mem_cache.get(key)
            if data is not None:
                self._mem_cache.move_to_end(key)
            return data

    def _mem_put(self, item_id: str, chunk_index: int, data: bytes):
        if not data or len(data) > self._mem_cache_max_bytes:
            return
        key = (item_id, chunk_index)
        with self._mem_cache_lock:
            old = self._mem_cache.pop(key, None)
            if old is not None:
                self._mem_cache_bytes -= len(old)
            self._mem_cache[key] = data
            self._mem_cache_bytes += len(data)
            while self._mem_cache_bytes > self._mem_cache_max_bytes and self._mem_cache:
                _, evicted = self._mem_cache.popitem(last=False)
                self._mem_cache_bytes -= len(evicted)

    def _mem_invalidate_item(self, item_id: str):
        with self._mem_cache_lock:
            for k in [k for k in self._mem_cache if k[0] == item_id]:
                evicted = self._mem_cache.pop(k, None)
                if evicted is not None:
                    self._mem_cache_bytes -= len(evicted)

    def _get_item_lock(self, item_id: str) -> threading.RLock:
        with self._item_locks_guard:
            lock = self._item_locks.get(item_id)
            if lock is None:
                if len(self._item_locks) > 2048:
                    self._item_locks.clear()
                lock = threading.RLock()
                self._item_locks[item_id] = lock
            return lock

    def _schedule_prefetch(self, item_id: str, next_chunk_idx: int, total_size: int):
        """Asynchronously warm the next chunk (N+1) for smooth sequential video/PDF streaming."""
        next_offset = next_chunk_idx * self.chunk_size
        if next_offset >= total_size:
            return
        chunk_path = self._get_chunk_path(item_id, next_chunk_idx)
        if os.path.exists(chunk_path):
            return
        key = (item_id, next_chunk_idx)
        with self._prefetch_guard:
            if key in self._prefetch_inflight:
                return
            self._prefetch_inflight.add(key)

        def _worker():
            try:
                self._ensure_chunk(item_id, next_chunk_idx, next_offset, total_size)
            except Exception:
                pass
            finally:
                with self._prefetch_guard:
                    self._prefetch_inflight.discard(key)

        try:
            self._prefetch_pool.submit(_worker)
        except Exception:
            with self._prefetch_guard:
                self._prefetch_inflight.discard(key)

    def _get_chunk_lock(self, item_id: str, chunk_index: int) -> threading.Lock:
        key = (item_id, chunk_index)
        with self._chunk_locks_guard:
            lock = self._chunk_locks.get(key)
            if lock is None:
                # Keep lock table bounded
                if len(self._chunk_locks) > 2048:
                    self._chunk_locks = {k: v for k, v in self._chunk_locks.items() if v.locked()}
                lock = threading.Lock()
                self._chunk_locks[key] = lock
            return lock

    def _get_item_dir(self, item_id: str) -> str:
        d = os.path.join(self.cache_dir, item_id)
        os.makedirs(d, exist_ok=True)
        return d

    def _get_chunk_path(self, item_id: str, chunk_index: int) -> str:
        return os.path.join(self._get_item_dir(item_id), f"chunk_{chunk_index}.bin")

    def _get_full_cache_path(self, item_id: str) -> str:
        return os.path.join(self._get_item_dir(item_id), "full.bin")

    def invalidate_item_cache(self, item_id: str):
        """Purge all cached chunks and full copy for an item when its cloud content changes."""
        with self._get_item_lock(item_id):
            self._mem_invalidate_item(item_id)
            item_dir = os.path.join(self.cache_dir, item_id)
            if os.path.isdir(item_dir):
                try:
                    shutil.rmtree(item_dir, ignore_errors=True)
                except Exception:
                    pass
            try:
                with self.db._get_connection() as conn:
                    conn.execute("DELETE FROM cache_blocks WHERE item_id = ?", (item_id,))
                    conn.execute("UPDATE items SET local_cache_path = NULL WHERE id = ?", (item_id,))
                    conn.commit()
            except Exception:
                pass

    def invalidate_if_changed(self, item_id: str, new_md5: str):
        """Invalidate local cache if the cloud MD5 checksum changed."""
        if not new_md5:
            return
        existing = self.db.get_item(item_id)
        if existing:
            old_md5 = existing.get("md5_checksum") or ""
            if old_md5 and old_md5 != new_md5:
                self.invalidate_item_cache(item_id)

    def read(self, item_id: str, offset: int, length: int, total_size: int) -> bytes:
        """Read requested byte slice from local cache or stream chunk from Google Drive."""
        if length <= 0 or total_size <= 0 or offset >= total_size:
            return b""
        if offset + length > total_size:
            length = total_size - offset

        # Serve directly from full local copy if offline-pinned or previously fully cached
        full_path = self._get_full_cache_path(item_id)
        if os.path.exists(full_path):
            try:
                with open(full_path, "rb") as f:
                    f.seek(offset)
                    return f.read(length)
            except FileNotFoundError:
                pass

        start_chunk = offset // self.chunk_size
        end_chunk = (offset + length - 1) // self.chunk_size

        result = bytearray()
        cur_offset = offset
        remaining = length

        for c_idx in range(start_chunk, end_chunk + 1):
            chunk_start_in_file = c_idx * self.chunk_size
            chunk_data = self._ensure_chunk(item_id, c_idx, chunk_start_in_file, total_size)
            if not chunk_data:
                break

            offset_in_chunk = cur_offset - chunk_start_in_file
            bytes_from_chunk = min(remaining, len(chunk_data) - offset_in_chunk)

            if bytes_from_chunk > 0:
                result.extend(chunk_data[offset_in_chunk:offset_in_chunk + bytes_from_chunk])
                cur_offset += bytes_from_chunk
                remaining -= bytes_from_chunk

            if remaining <= 0:
                break

        # Schedule background read-ahead for chunks (end_chunk + 1) and (end_chunk + 2)
        for ahead in (1, 2):
            if (end_chunk + ahead) * self.chunk_size < total_size:
                self._schedule_prefetch(item_id, end_chunk + ahead, total_size)

        return bytes(result)

    def _ensure_chunk(self, item_id: str, chunk_index: int, chunk_offset: int, total_size: int) -> bytes:
        chunk_len = min(self.chunk_size, total_size - chunk_offset)
        if chunk_len <= 0:
            return b""

        # Fast path: serve hot chunk directly from in-memory LRU cache (0 disk I/O, 0 SQLite writes!)
        mem_data = self._mem_get(item_id, chunk_index)
        if mem_data is not None and len(mem_data) == chunk_len:
            return mem_data

        chunk_path = self._get_chunk_path(item_id, chunk_index)
        chunk_lock = self._get_chunk_lock(item_id, chunk_index)

        with chunk_lock:
            mem_data = self._mem_get(item_id, chunk_index)
            if mem_data is not None and len(mem_data) == chunk_len:
                return mem_data

            now = int(time.time())

            if os.path.exists(chunk_path):
                try:
                    with open(chunk_path, "rb") as f:
                        data = f.read()
                    if len(data) == chunk_len:
                        self._mem_put(item_id, chunk_index, data)
                        # Throttle SQLite last_access updates to at most once per 60s per chunk
                        la_key = (item_id, chunk_index)
                        if now - self._last_access_written.get(la_key, 0) >= 60:
                            self._last_access_written[la_key] = now
                            if len(self._last_access_written) > 4096:
                                self._last_access_written.clear()
                            try:
                                with self.db._get_connection() as conn:
                                    conn.execute(
                                        "UPDATE cache_blocks SET last_access = ? WHERE item_id = ? AND chunk_index = ?",
                                        (now, item_id, chunk_index),
                                    )
                                    conn.commit()
                            except Exception:
                                pass
                        return data
                except OSError:
                    pass

            data = self.api.read_range(item_id, chunk_offset, chunk_len)
            if len(data) != chunk_len:
                # Only fall back to full download for reasonably small files (<= 32 MB) so
                # large video reads never hang synchronously trying to download hundreds of MB.
                if total_size <= 32 * 1024 * 1024:
                    full_path = self._get_full_cache_path(item_id)
                    if self.api.download_full_file(item_id, full_path) and os.path.exists(full_path) and os.path.getsize(full_path) == total_size:
                        with open(full_path, "rb") as f:
                            f.seek(chunk_offset)
                            data = f.read(chunk_len)
                    elif os.path.exists(full_path):
                        try:
                            os.remove(full_path)
                        except OSError:
                            pass
                if len(data) != chunk_len:
                    raise OSError(f"Incomplete range read: expected {chunk_len} bytes, got {len(data)}")

            tmp_path = f"{chunk_path}.{threading.get_ident()}.tmp"
            with self._get_item_lock(item_id):
                os.makedirs(os.path.dirname(chunk_path), exist_ok=True)
                try:
                    with open(tmp_path, "wb") as f:
                        f.write(data)
                    os.replace(tmp_path, chunk_path)
                except Exception:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    raise

            with self.db._get_connection() as conn:
                conn.execute("""
                INSERT INTO cache_blocks (item_id, chunk_index, offset, length, cached_at, last_access, is_dirty)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(item_id, chunk_index) DO UPDATE SET last_access=excluded.last_access;
                """, (item_id, chunk_index, chunk_offset, len(data), now, now))
                conn.commit()

            self._mem_put(item_id, chunk_index, data)
            self._last_access_written[(item_id, chunk_index)] = now
            self.enforce_quota_if_needed()
            return data

    def pin_file_offline(self, item_id: str, total_size: int = 0, export_mode: str = "OPEN_DOCUMENT") -> bool:
        """Download entire file (or export Google Workspace doc) for full offline availability."""
        item = self.db.get_item(item_id)
        if item and is_google_workspace_doc(item.get("mime_type", "")):
            exported = export_document_offline(self.api, item, self._get_item_dir(item_id), mode=export_mode)
            if exported:
                self.db.set_pinned(item_id, True)
                self.db.update_sync_status(item_id, "pinned", local_cache_path=exported)
                return True
            return False

        full_path = self._get_full_cache_path(item_id)
        success = self.api.download_full_file(item_id, full_path)
        if success:
            self.db.set_pinned(item_id, True)
            self.db.update_sync_status(item_id, "pinned", local_cache_path=full_path)
        return success

    def pin_folder_offline(self, folder_id: str, account_id: str) -> int:
        """Recursively mark a folder and all its descendants as pinned for background offline hydration."""
        pinned_count = 0
        stack = [folder_id]
        visited = set()
        while stack:
            curr = stack.pop()
            if curr in visited:
                continue
            visited.add(curr)
            self.db.set_pinned(curr, True)
            pinned_count += 1
            for child in self.db.get_children(curr, account_id=account_id):
                if child.get("is_directory"):
                    stack.append(child["id"])
                else:
                    self.db.set_pinned(child["id"], True)
                    pinned_count += 1
        return pinned_count

    def unpin_file(self, item_id: str):
        """Unpin file and free full local cached copy."""
        with self._get_item_lock(item_id):
            self._mem_invalidate_item(item_id)
            item = self.db.get_item(item_id)
            lp = item.get("local_cache_path") if item else None
            if lp and os.path.exists(lp):
                try:
                    os.remove(lp)
                except Exception:
                    pass
            full_path = self._get_full_cache_path(item_id)
            if os.path.exists(full_path):
                try:
                    os.remove(full_path)
                except Exception:
                    pass
            self.db.set_pinned(item_id, False)
            self.db.update_sync_status(item_id, "online_only", local_cache_path=None)

    def write_direct(self, item_id: str, data: bytes) -> str:
        """Write modified file directly to full cache atomically and mark dirty for sync worker."""
        with self._get_item_lock(item_id):
            self._mem_invalidate_item(item_id)
            item_dir = self._get_item_dir(item_id)
            full_path = os.path.join(item_dir, "full.bin")
            tmp_path = f"{full_path}.{threading.get_ident()}.tmp"
            try:
                with open(tmp_path, "wb") as f:
                    f.write(data)
                os.replace(tmp_path, full_path)
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise
            # Purge stale chunk_*.bin files so full.bin is the sole source of truth
            try:
                for fname in os.listdir(item_dir):
                    if fname.startswith("chunk_") and fname.endswith(".bin"):
                        try:
                            os.remove(os.path.join(item_dir, fname))
                        except OSError:
                            pass
                with self.db._get_connection() as conn:
                    conn.execute("DELETE FROM cache_blocks WHERE item_id = ?", (item_id,))
                    conn.commit()
            except Exception:
                pass
            self.db.update_sync_status(item_id, "syncing", local_cache_path=full_path)
            return full_path

    def enforce_quota_if_needed(self, force: bool = False):
        """Evict oldest unpinned chunks if cache exceeds quota (throttled to avoid constant os.walk)."""
        now = time.time()
        if not force and (now - self._last_quota_check < 30.0):
            return
        if not self._quota_lock.acquire(blocking=False):
            return
        try:
            self._last_quota_check = now
            total_cache = 0
            for root, _dirs, files in os.walk(self.cache_dir):
                for file in files:
                    try:
                        total_cache += os.path.getsize(os.path.join(root, file))
                    except OSError:
                        pass

            if total_cache > self.max_cache_bytes:
                with self.db._get_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute("""
                    SELECT b.item_id, b.chunk_index
                    FROM cache_blocks b
                    JOIN items i ON b.item_id = i.id
                    WHERE i.is_pinned = 0
                    ORDER BY b.last_access ASC
                    LIMIT 50;
                    """)
                    rows = cursor.fetchall()

                    for row in rows:
                        item_id, chunk_index = row[0], row[1]
                        chunk_lock = self._get_chunk_lock(item_id, chunk_index)
                        with chunk_lock:
                            p = self._get_chunk_path(item_id, chunk_index)
                            if os.path.exists(p):
                                try:
                                    os.remove(p)
                                except Exception:
                                    pass
                            cursor.execute("DELETE FROM cache_blocks WHERE item_id = ? AND chunk_index = ?", (item_id, chunk_index))
                    conn.commit()
        finally:
            self._quota_lock.release()
