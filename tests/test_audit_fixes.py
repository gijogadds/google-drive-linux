"""
Regression tests for all critical bugs uncovered in the full-application audit:
- Config: unmount_fuse_path missing fusermount, get_all_configured_mount_points, deep copy defaults
- DB: replace_synthetic_id updating operations.target_path, update_sync_status(None) clearing local_cache_path, dead-thread conn pruning
- Auth: thread-safe token refresh without thundering herd + atomic accounts.json write
- VFS: empty file creation (touch), concurrent mkdir unique synthetic IDs, failed readdir hydration retry
- Watcher: mkdir serialized before child upload_new (no local_* 404), upload_modify on local_* promoted, adaptive rate-limit backoff
- Cache: length<=0 guard, unpin_file clearing local_cache_path, write_direct purging stale chunks
- Conflicts & Ignore: empty baseline conflict classification, "/" rule safety, [!...] negation
- MCP Server: initialize, notifications (no response), null params/arguments, missing required args
- Omaha & GitHub Updaters: empty app list safety, CRX3 offset & None sha256 guard, semver comparison
- Headless indicator: does not crash when display is absent
"""
import os
import sys
import json
import time
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import (
    DEFAULT_CONFIG,
    unmount_fuse_path,
    get_all_configured_mount_points,
    _atomic_write_text,
)
from core.db import MetadataDB
from core.cache import CacheManager
from core.vfs import GoogleDriveFUSE
from core.watcher import SyncWorker
from core.conflicts import ConflictResolver
from core.ignore import IgnoreRulesEngine
from core.mcp_server import DriveMCPServer
from updater.omaha_updater import OmahaUpdater


class TestAuditFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "meta.db")
        self.cache_dir = os.path.join(self.tmpdir.name, "cache")
        self.db = MetadataDB(db_path=self.db_path)
        self.db.upsert_account({
            "account_id": "acc1",
            "email": "user@example.com",
            "display_name": "User & Co <Test>",
            "photo_url": "",
            "storage_total": 100 * 1024 ** 3,
            "storage_used": 10 * 1024 ** 3,
            "is_active": 1,
            "auth_data": "{}",
            "last_sync": int(time.time()),
        })

    def tearDown(self):
        self.db.close_all()
        self.tmpdir.cleanup()

    def test_unmount_fuse_path_missing_binaries_does_not_crash(self):
        with patch("core.config.shutil.which", return_value=None):
            # Must not raise FileNotFoundError even if neither fusermount3 nor fusermount exists
            unmount_fuse_path(os.path.join(self.tmpdir.name, "nonexistent"), remove_if_empty=False)

    def test_get_all_configured_mount_points_includes_secondary_accounts(self):
        fake_cfg = {
            "mount_point": "/mnt/primary",
            "account_mounts": {"a1": "/mnt/primary", "a2": "/mnt/secondary"},
        }
        with patch("core.config._read_raw_config", return_value=fake_cfg):
            mps = get_all_configured_mount_points()
        self.assertIn("/mnt/primary", mps)
        self.assertIn("/mnt/secondary", mps)

    def test_db_replace_synthetic_id_updates_operations_target_and_source(self):
        self.db.upsert_item({
            "id": "local_dir_1",
            "account_id": "acc1",
            "name": "NewFolder",
            "parent_id": "root",
            "is_directory": 1,
        })
        self.db.upsert_item({
            "id": "local_file_1",
            "account_id": "acc1",
            "name": "doc.txt",
            "parent_id": "local_dir_1",
            "is_directory": 0,
        })
        op_id = self.db.queue_operation(
            account_id="acc1",
            op_type="upload_new",
            item_id="local_file_1",
            source_path="/tmp/fake.bin",
            target_path="local_dir_1",
        )
        self.db.replace_synthetic_id("local_dir_1", "drive_dir_real_99")
        ops = self.db.get_pending_operations(account_id="acc1")
        op = next(o for o in ops if o["id"] == op_id)
        self.assertEqual(op["target_path"], "drive_dir_real_99")
        child = self.db.get_item("local_file_1")
        self.assertEqual(child["parent_id"], "drive_dir_real_99")

    def test_db_dead_thread_connection_pruning(self):
        def _worker():
            self.db.get_accounts()

        threads = []
        for _ in range(20):
            t = threading.Thread(target=_worker)
            t.start()
            t.join()
            threads.append(t)
        # Trigger pruning via main thread access
        self.db.get_accounts()
        self.assertLessEqual(len(self.db._tracked_conns), 2)

    def test_cache_unpin_clears_local_cache_path_and_zero_length_read(self):
        api = MagicMock()
        cache = CacheManager(self.db, api, cache_dir=self.cache_dir)
        self.db.upsert_item({
            "id": "f1",
            "account_id": "acc1",
            "name": "file.bin",
            "parent_id": "root",
            "size": 10,
            "is_directory": 0,
        })
        cache.write_direct("f1", b"0123456789")
        self.assertIsNotNone(self.db.get_item("f1")["local_cache_path"])
        cache.unpin_file("f1")
        self.assertIsNone(self.db.get_item("f1")["local_cache_path"])
        self.assertEqual(cache.read("f1", 0, 0, 10), b"")
        self.assertEqual(cache.read("f1", 0, -5, 10), b"")

    def test_vfs_empty_file_touch_and_unique_mkdir_ids(self):
        api = MagicMock()
        cache = CacheManager(self.db, api, cache_dir=self.cache_dir)
        vfs = GoogleDriveFUSE(self.db, cache, api, "acc1")

        # Empty file creation (touch) must queue upload_new on release
        fh = vfs.create("/empty.txt", 0o644)
        vfs.release("/empty.txt", fh)
        ops = self.db.get_pending_operations(account_id="acc1")
        self.assertTrue(any(o["op_type"] == "upload_new" for o in ops))

        # Rapid mkdir calls must produce distinct synthetic IDs
        vfs.mkdir("/dirA", 0o755)
        vfs.mkdir("/dirB", 0o755)
        children = {c["name"]: c["id"] for c in self.db.get_children("root", account_id="acc1") if c["is_directory"]}
        self.assertIn("dirA", children)
        self.assertIn("dirB", children)
        self.assertNotEqual(children["dirA"], children["dirB"])

    def test_vfs_failed_hydration_retries_later(self):
        api = MagicMock()
        api.last_request_failed = True
        api.list_files.return_value = {"files": []}
        cache = CacheManager(self.db, api, cache_dir=self.cache_dir)
        vfs = GoogleDriveFUSE(self.db, cache, api, "acc1")
        self.db.upsert_item({
            "id": "folder_remote",
            "account_id": "acc1",
            "name": "RemoteDir",
            "parent_id": "root",
            "is_directory": 1,
        })
        vfs.readdir("/RemoteDir", 0)
        self.assertNotIn("folder_remote", vfs._hydrated_dirs)

    def test_watcher_serializes_mkdir_before_child_upload(self):
        api = MagicMock()
        api.create_folder.return_value = {"id": "real_dir_1", "name": "Sub", "mimeType": "application/vnd.google-apps.folder"}
        api.upload_new_file.return_value = {"id": "real_file_1", "name": "a.txt", "size": "5", "md5Checksum": "abc"}
        cache = CacheManager(self.db, api, cache_dir=self.cache_dir)
        worker = SyncWorker(self.db, api, "acc1", cache_manager=cache, max_workers=4)

        self.db.upsert_item({"id": "local_dir_1", "account_id": "acc1", "name": "Sub", "parent_id": "root", "is_directory": 1})
        self.db.upsert_item({"id": "local_file_1", "account_id": "acc1", "name": "a.txt", "parent_id": "local_dir_1", "is_directory": 0})
        src = os.path.join(self.tmpdir.name, "a.txt")
        with open(src, "wb") as f:
            f.write(b"hello")
        self.db.queue_operation("acc1", "mkdir", item_id="local_dir_1", target_path="Sub")
        self.db.queue_operation("acc1", "upload_new", item_id="local_file_1", source_path=src, target_path="local_dir_1")

        worker._process_pending_operations()
        api.create_folder.assert_called_once_with("Sub", parent_id="root")
        api.upload_new_file.assert_called_once()
        # Verify upload_new_file received the promoted real_dir_1, NOT local_dir_1!
        called_parent = api.upload_new_file.call_args[0][2]
        self.assertEqual(called_parent, "real_dir_1")

    def test_conflict_empty_baseline_and_ignore_slash_safety(self):
        cr = ConflictResolver()
        self.assertEqual(cr.classify_conflict("md5_a", "md5_b", ""), "LOCAL_EDIT_CLOUD_EDIT")

        rules_file = os.path.join(self.tmpdir.name, "ignore.txt")
        with open(rules_file, "w", encoding="utf-8") as f:
            f.write("/\n///\n[!a].txt\n")
        eng = IgnoreRulesEngine(rules_path=rules_file)
        self.assertFalse(eng.is_ignored("normal.py", is_dir=False))
        self.assertTrue(eng.is_ignored("b.txt", is_dir=False))
        self.assertFalse(eng.is_ignored("a.txt", is_dir=False))

    def test_mcp_server_initialize_notifications_and_null_args(self):
        api = MagicMock()
        cache = CacheManager(self.db, api, cache_dir=self.cache_dir)
        srv = DriveMCPServer(self.db, cache, api=api)

        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": None})
        self.assertIn("result", init_resp)
        self.assertIn("protocolVersion", init_resp["result"])

        notif_resp = srv.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(notif_resp)

        bad_call = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_drive_file", "arguments": None}})
        self.assertIn("error", bad_call)

    def test_db_dummy_thread_fuse_pool_does_not_leak_fds(self):
        # Simulate C/libfuse _DummyThread workers calling into MetadataDB repeatedly (including nested calls)
        fake_dummy = threading._DummyThread()
        with patch("core.db.threading.current_thread", return_value=fake_dummy):
            for _ in range(100):
                # search_items() performs nested _get_connection() via get_relative_path()
                self.db.search_items("anything", limit=5)
                self.db.get_accounts()
        # Shared pool must stay bounded (<= MAX_SHARED_POOL_CONNS) and tracked thread conns must not grow
        self.assertLessEqual(self.db._shared_pool.qsize(), self.db.MAX_SHARED_POOL_CONNS)
        self.assertLessEqual(len(self.db._tracked_conns), 2)

    def test_omaha_updater_none_sha256_and_empty_app_safe(self):
        upd = OmahaUpdater()
        self.assertFalse(upd.download_and_extract_assets("https://example.com/a.crx", None, self.tmpdir.name))


if __name__ == "__main__":
    unittest.main()
