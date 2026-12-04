#!/usr/bin/env python3
"""
Comprehensive automated test suite for the Google Drive Linux evolution:
- Token Bucket Rate Limiter & Shared Cooldown + BandwidthThrottle
- Thread-Local SQLite Connection Pool
- VFS Path LRU Cache & Invalidation
- CacheManager Background Read-Ahead Prefetching
- Virtual /Com estrela & /Lixeira Folders
- Linux inotify Real-Time LocalSync Watcher
- Expanded MCP Server Tools (list_folder, list_shared_items, permissions, share, shortcut, Doc export)
"""
import errno
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.api import AccountRateLimiter, BandwidthThrottle
from core.cache import CacheManager
from core.db import MetadataDB
from core.local_sync import LinuxInotifyWatcher
from core.mcp_server import DriveMCPServer
from core.vfs import GoogleDriveFUSE, FuseOSError


class DummyRangeAPI:
    def __init__(self, chunk_size_bytes):
        self.chunk_size_bytes = chunk_size_bytes
        self.range_calls = []

    def read_range(self, file_id, offset, length):
        self.range_calls.append((file_id, offset, length))
        return bytes([65 + (offset // self.chunk_size_bytes) % 26]) * length

    def export_google_doc(self, file_id, export_mime, dest_path):
        with open(dest_path, "w", encoding="utf-8") as f:
            f.write(f"EXPORTED:{file_id}:{export_mime}")
        return True

    def list_permissions(self, file_id):
        return [{"id": "p1", "type": "user", "role": "writer", "emailAddress": "alice@test.com"}]

    def create_permission(self, file_id, role="reader", perm_type="user", email_address=None, **kwargs):
        return {"id": "p_new", "type": perm_type, "role": role, "emailAddress": email_address}

    def create_shortcut(self, target_id, name=None, parent_id="root"):
        return {"id": "sc_new", "name": name or "Atalho", "shortcutDetails": {"targetId": target_id}}


class TestEvolutionSuite(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "evo.db")
        self.db = MetadataDB(db_path=self.db_path)
        self.acc_id = "acc_evo"
        self.db.upsert_account({
            "account_id": self.acc_id,
            "email": "evo@exemplo.com",
            "display_name": "Evo User",
            "photo_url": "",
            "storage_total": 50 * 1024**3,
            "storage_used": 1 * 1024**3,
            "is_active": 1,
            "auth_data": "{}",
            "last_sync": int(time.time()),
        })

    def tearDown(self):
        self.db.close_all()
        self.tmpdir.cleanup()

    def test_rate_limiter_and_bandwidth_throttle(self):
        limiter = AccountRateLimiter(rate_per_sec=100.0, burst=2.0)
        limiter.acquire()
        limiter.acquire()
        # Notify short cooldown and ensure acquire waits
        limiter.notify_rate_limit(cooldown_sec=0.5)
        t0 = time.monotonic()
        limiter.acquire()
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.45)

        throttle = BandwidthThrottle(limit_kbps=0)  # unlimited should be instant
        t1 = time.monotonic()
        throttle.consume(1024 * 1024)
        self.assertLess(time.monotonic() - t1, 0.1)

    def test_thread_local_sqlite_pool(self):
        with self.db._get_connection() as c1:
            id1 = id(c1)
        with self.db._get_connection() as c2:
            id2 = id(c2)
        self.assertEqual(id1, id2, "Same thread should reuse persistent SQLite connection")

        other_ids = []
        def _worker():
            with self.db._get_connection() as ct:
                other_ids.append(id(ct))
            self.db.close_thread_connection()

        t = threading.Thread(target=_worker)
        t.start()
        t.join()
        self.assertEqual(len(other_ids), 1)
        self.assertNotEqual(id1, other_ids[0], "Different thread must get its own SQLite connection")

    def test_cache_read_ahead_prefetch(self):
        chunk_mb = 1
        chunk_bytes = chunk_mb * 1024 * 1024
        total_size = 2 * chunk_bytes
        self.db.upsert_item({
            "id": "video_1",
            "account_id": self.acc_id,
            "name": "video.mp4",
            "parent_id": "root",
            "mime_type": "video/mp4",
            "is_directory": 0,
            "size": total_size,
            "modified_time": int(time.time()),
        })
        api = DummyRangeAPI(chunk_bytes)
        cache_dir = os.path.join(self.tmpdir.name, "cache")
        cache = CacheManager(self.db, api, chunk_size_mb=chunk_mb, cache_dir=cache_dir)

        data = cache.read("video_1", 0, 1024, total_size)
        self.assertEqual(len(data), 1024)
        self.assertEqual(data[:4], b"AAAA")

        # Give background prefetcher a moment to warm chunk 1
        chunk1_path = os.path.join(cache_dir, "video_1", "chunk_1.bin")
        for _ in range(30):
            if os.path.exists(chunk1_path):
                break
            time.sleep(0.05)
        self.assertTrue(os.path.exists(chunk1_path), "Chunk N+1 should be prefetched asynchronously")

    def test_starred_trash_virtual_folders_and_vfs_cache(self):
        now = int(time.time())
        self.db.upsert_items_batch([
            {
                "id": "star_1",
                "account_id": self.acc_id,
                "name": "Importante.pdf",
                "parent_id": "root",
                "mime_type": "application/pdf",
                "is_directory": 0,
                "size": 100,
                "is_starred": 1,
                "is_trashed": 0,
                "modified_time": now,
            },
            {
                "id": "trash_1",
                "account_id": self.acc_id,
                "name": "Apagado.txt",
                "parent_id": "root",
                "mime_type": "text/plain",
                "is_directory": 0,
                "size": 50,
                "is_starred": 0,
                "is_trashed": 1,
                "modified_time": now,
            },
        ])
        api = DummyRangeAPI(1024 * 1024)
        cache = CacheManager(self.db, api, chunk_size_mb=1, cache_dir=os.path.join(self.tmpdir.name, "c2"))
        vfs = GoogleDriveFUSE(self.db, cache, api, self.acc_id)

        root_entries = vfs.readdir("/", None)
        self.assertIn("Com estrela", root_entries)
        self.assertIn("Lixeira", root_entries)

        self.assertIn("Importante.pdf", vfs.readdir("/Com estrela", None))
        st_star = vfs.getattr("/Com estrela/Importante.pdf")
        self.assertEqual(st_star["st_size"], 100)

        self.assertIn("Apagado.txt", vfs.readdir("/Lixeira", None))
        st_tr = vfs.getattr("/Lixeira/Apagado.txt")
        self.assertEqual(stat.S_IMODE(st_tr["st_mode"]), 0o444)

        with self.assertRaises(FuseOSError) as cm:
            vfs.open("/Lixeira/Apagado.txt", os.O_WRONLY)
        self.assertEqual(cm.exception.errno, errno.EACCES)

        # Verify VFS path cache invalidates cleanly on mkdir
        vfs.mkdir("/NovaPastaCache", 0o755)
        self.assertIsNotNone(vfs._resolve_item("/NovaPastaCache"))
        vfs.unlink("/NovaPastaCache")
        self.assertIsNone(vfs._resolve_item("/NovaPastaCache"))

    def test_linux_inotify_realtime_watcher(self):
        ev = threading.Event()
        watcher = LinuxInotifyWatcher(ev)
        if not watcher.available:
            self.skipTest("Linux inotify unavailable on this host")
        watch_dir = os.path.join(self.tmpdir.name, "watched")
        os.makedirs(watch_dir, exist_ok=True)
        watcher.sync_watches([watch_dir])
        watcher.start()
        try:
            with open(os.path.join(watch_dir, "hello.txt"), "w", encoding="utf-8") as f:
                f.write("realtime!")
            self.assertTrue(ev.wait(timeout=3.0), "inotify must trigger dirty event on file write")
        finally:
            watcher.stop()

    def test_mcp_server_expanded_tools(self):
        now = int(time.time())
        self.db.upsert_items_batch([
            {
                "id": "gdoc_1",
                "account_id": self.acc_id,
                "name": "Roadmap",
                "parent_id": "__shared__",
                "mime_type": "application/vnd.google-apps.document",
                "is_directory": 0,
                "shared_with_me": 1,
                "owned_by_me": 0,
                "modified_time": now,
            }
        ])
        api = DummyRangeAPI(1024 * 1024)
        cache = CacheManager(self.db, api, chunk_size_mb=1, cache_dir=os.path.join(self.tmpdir.name, "c3"))
        mcp = DriveMCPServer(self.db, cache, api=api)

        tools = mcp.handle_request({"id": 1, "method": "tools/list"})["result"]["tools"]
        names = {t["name"] for t in tools}
        for expected in ("search_drive", "get_sync_status", "read_drive_file", "list_folder", "list_shared_items", "list_permissions", "share_drive_item", "create_shortcut"):
            self.assertIn(expected, names)

        # Read Google Doc via export
        r_doc = mcp.handle_request({"id": 2, "method": "tools/call", "params": {"name": "read_drive_file", "arguments": {"item_id": "gdoc_1"}}})
        self.assertIn("EXPORTED:gdoc_1:text/plain", r_doc["result"]["content"][0]["text"])

        # List shared items
        r_sh = mcp.handle_request({"id": 3, "method": "tools/call", "params": {"name": "list_shared_items", "arguments": {}}})
        sh_data = json.loads(r_sh["result"]["content"][0]["text"])
        self.assertEqual(len(sh_data["shared_with_me"]), 1)

        # Share & shortcut
        r_perm = mcp.handle_request({"id": 4, "method": "tools/call", "params": {"name": "share_drive_item", "arguments": {"item_id": "gdoc_1", "email": "bob@test.com", "role": "writer"}}})
        self.assertIn("p_new", r_perm["result"]["content"][0]["text"])

        r_sc = mcp.handle_request({"id": 5, "method": "tools/call", "params": {"name": "create_shortcut", "arguments": {"target_id": "gdoc_1"}}})
        self.assertIn("sc_new", r_sc["result"]["content"][0]["text"])

    def test_resumable_upload_session_persistence_and_keepalive_pool(self):
        """Operations persist resumable session_url, requeue on restart, and DriveAPI initializes urllib3 Keep-Alive pool."""
        from core.api import DriveAPI, HAS_URLLIB3
        op_id = self.db.queue_operation(self.acc_id, "upload_new", item_id="local_99", source_path="/tmp/big.bin", total_bytes=1024)
        self.db.update_operation_status(op_id, "running")
        self.db.save_operation_session(op_id, "https://www.googleapis.com/upload/drive/v3/files?upload_id=abc123", 512)

        # Simulate daemon restart -> requeue interrupted running operations
        self.db.requeue_interrupted_operations(self.acc_id)
        pending = self.db.get_pending_operations(account_id=self.acc_id)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["session_url"], "https://www.googleapis.com/upload/drive/v3/files?upload_id=abc123")
        self.assertEqual(pending[0]["bytes_transferred"], 512)

        # Verify urllib3 Keep-Alive pool initializes cleanly when urllib3 is available
        class _DummyAuth:
            def get_valid_token(self, acc):
                return "tok"
        api = DriveAPI(_DummyAuth(), self.acc_id)
        if HAS_URLLIB3:
            self.assertIsNotNone(api._http_pool)


if __name__ == "__main__":
    unittest.main(verbosity=2)
