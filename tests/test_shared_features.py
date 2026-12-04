#!/usr/bin/env python3
"""
Automated test suite for Shared Folders, Shared Files, Shared Drives (Team Drives),
Google Drive Shortcuts, POSIX Read-Only Permissions, and Nautilus path resolution.
"""
import errno
import json
import os
import stat
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.db import MetadataDB
from core.vfs import GoogleDriveFUSE, FuseOSError
from core.watcher import SyncWorker


class FakeCache:
    def __init__(self, payloads=None):
        self.payloads = payloads or {}
        self.read_calls = []

    def read(self, item_id, offset, size, total_size):
        self.read_calls.append((item_id, offset, size, total_size))
        data = self.payloads.get(item_id, b"")
        return data[offset:offset + size]

    def write_direct(self, item_id, data):
        self.payloads[item_id] = data
        return f"/tmp/fake_cache_{item_id}"

    def invalidate_if_changed(self, item_id, new_md5):
        pass


class FakeAPI:
    def __init__(self):
        self.shared_pages = {}
        self.drives = []
        self.drive_files = {}
        self.folder_files = {}

    def list_shared_with_me(self, page_size=200, page_token=None):
        return self.shared_pages.get(page_token, {"files": []})

    def list_shared_drives(self, page_size=100, page_token=None):
        return {"drives": self.drives}

    def list_shared_drive_files(self, drive_id, parent_id=None, page_size=200, page_token=None):
        return {"files": self.drive_files.get((drive_id, parent_id or drive_id), [])}

    def list_files(self, q="trashed = false", page_size=100, page_token=None, drive_id=None):
        for fid, files in self.folder_files.items():
            if f"'{fid}' in parents" in q:
                return {"files": files}
        return {"files": []}


class TestSharedFoldersAndFiles(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_shared.db")
        self.db = MetadataDB(db_path=self.db_path)
        self.acc_id = "acc_test_shared"
        self.db.upsert_account({
            "account_id": self.acc_id,
            "email": "usuario@exemplo.com",
            "display_name": "Usuário Teste",
            "photo_url": "",
            "storage_total": 100 * 1024**3,
            "storage_used": 10 * 1024**3,
            "is_active": 1,
            "auth_data": "{}",
            "last_sync": int(time.time()),
        })
        self.api = FakeAPI()
        self.cache = FakeCache(payloads={
            "target_bin_1": b"CONTEUDO_BINARIO_ATALHO",
            "file_contrato": b"PDF_CONTRATO_CONFIDENCIAL",
        })
        self.vfs = GoogleDriveFUSE(self.db, self.cache, self.api, self.acc_id, mount_point="")

    def tearDown(self):
        self.db.close_all()
        self.tmpdir.cleanup()

    def test_shared_with_me_isolation_and_resolution(self):
        """Own shared files stay in My Drive; Shared with Me resolves without ENOENT and does not flatten children."""
        now = int(time.time())
        self.db.upsert_items_batch([
            # Own file that I shared with others -> must stay in My Drive, NOT in Compartilhados comigo
            {
                "id": "my_shared_file",
                "account_id": self.acc_id,
                "name": "MeuDocumentoPublico.pdf",
                "parent_id": "root",
                "mime_type": "application/pdf",
                "is_directory": 0,
                "size": 1024,
                "is_shared": 1,
                "shared_with_me": 0,
                "owned_by_me": 1,
                "modified_time": now,
            },
            # Folder shared WITH me whose parent is an external folder ID not in my DB
            {
                "id": "shared_dir_1",
                "account_id": self.acc_id,
                "name": "Projeto Cliente",
                "parent_id": "external_owner_folder_999",
                "mime_type": "application/vnd.google-apps.folder",
                "is_directory": 1,
                "is_shared": 1,
                "shared_with_me": 1,
                "owned_by_me": 0,
                "sharing_user": "Maria <maria@cliente.com>",
                "can_add_children": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
                "modified_time": now,
            },
            # Child file inside the shared folder
            {
                "id": "file_contrato",
                "account_id": self.acc_id,
                "name": "contrato.pdf",
                "parent_id": "shared_dir_1",
                "mime_type": "application/pdf",
                "is_directory": 0,
                "size": 25,
                "is_shared": 1,
                "shared_with_me": 1,
                "owned_by_me": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
                "modified_time": now,
            },
        ])

        root_entries = self.vfs.readdir("/", None)
        self.assertIn("MeuDocumentoPublico.pdf", root_entries)
        self.assertIn("Compartilhados comigo", root_entries)

        shared_entries = self.vfs.readdir("/Compartilhados comigo", None)
        self.assertIn("Projeto Cliente", shared_entries)
        self.assertNotIn("MeuDocumentoPublico.pdf", shared_entries)
        self.assertNotIn("contrato.pdf", shared_entries)

        # Must resolve cleanly without ENOENT!
        st_dir = self.vfs.getattr("/Compartilhados comigo/Projeto Cliente")
        self.assertTrue(stat.S_ISDIR(st_dir["st_mode"]))
        self.assertEqual(stat.S_IMODE(st_dir["st_mode"]), 0o555)

        sub_entries = self.vfs.readdir("/Compartilhados comigo/Projeto Cliente", None)
        self.assertIn("contrato.pdf", sub_entries)

        st_file = self.vfs.getattr("/Compartilhados comigo/Projeto Cliente/contrato.pdf")
        self.assertTrue(stat.S_ISREG(st_file["st_mode"]))
        self.assertEqual(stat.S_IMODE(st_file["st_mode"]), 0o444)

        fh = self.vfs.open("/Compartilhados comigo/Projeto Cliente/contrato.pdf", os.O_RDONLY)
        data = self.vfs.read("/Compartilhados comigo/Projeto Cliente/contrato.pdf", 25, 0, fh)
        self.assertEqual(data, b"PDF_CONTRATO_CONFIDENCIAL")

        # Relative path reconstruction for search
        rel = self.db.get_relative_path("file_contrato")
        self.assertEqual(rel, "Compartilhados comigo/Projeto Cliente/contrato.pdf")

    def test_readonly_permissions_enforced(self):
        """Read-only shared items and virtual roots must reject write/mkdir/unlink/rename with EACCES."""
        now = int(time.time())
        self.db.upsert_items_batch([
            {
                "id": "ro_dir",
                "account_id": self.acc_id,
                "name": "Somente Leitura",
                "parent_id": "__shared__",
                "mime_type": "application/vnd.google-apps.folder",
                "is_directory": 1,
                "shared_with_me": 1,
                "owned_by_me": 0,
                "can_add_children": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
                "modified_time": now,
            },
            {
                "id": "ro_file",
                "account_id": self.acc_id,
                "name": "leia.txt",
                "parent_id": "ro_dir",
                "mime_type": "text/plain",
                "is_directory": 0,
                "size": 10,
                "owned_by_me": 0,
                "can_edit": 0,
                "can_rename": 0,
                "can_trash": 0,
                "modified_time": now,
            },
            {
                "id": "rw_dir",
                "account_id": self.acc_id,
                "name": "Pasta Editavel",
                "parent_id": "__shared__",
                "mime_type": "application/vnd.google-apps.folder",
                "is_directory": 1,
                "shared_with_me": 1,
                "owned_by_me": 0,
                "can_add_children": 1,
                "can_edit": 1,
                "can_rename": 1,
                "can_trash": 1,
                "modified_time": now,
            },
        ])

        # Virtual root /Compartilhados comigo must block mkdir & create
        with self.assertRaises(FuseOSError) as cm:
            self.vfs.mkdir("/Compartilhados comigo/NovaPasta", 0o755)
        self.assertEqual(cm.exception.errno, errno.EACCES)

        with self.assertRaises(FuseOSError) as cm:
            self.vfs.create("/Compartilhados comigo/novo.txt", 0o644)
        self.assertEqual(cm.exception.errno, errno.EACCES)

        # Read-only shared folder blocks mkdir, create, unlink, rename
        with self.assertRaises(FuseOSError) as cm:
            self.vfs.mkdir("/Compartilhados comigo/Somente Leitura/Sub", 0o755)
        self.assertEqual(cm.exception.errno, errno.EACCES)

        with self.assertRaises(FuseOSError) as cm:
            self.vfs.open("/Compartilhados comigo/Somente Leitura/leia.txt", os.O_WRONLY)
        self.assertEqual(cm.exception.errno, errno.EACCES)

        with self.assertRaises(FuseOSError) as cm:
            self.vfs.unlink("/Compartilhados comigo/Somente Leitura/leia.txt")
        self.assertEqual(cm.exception.errno, errno.EACCES)

        with self.assertRaises(FuseOSError) as cm:
            self.vfs.rename(
                "/Compartilhados comigo/Somente Leitura/leia.txt",
                "/Compartilhados comigo/Somente Leitura/outro.txt",
            )
        self.assertEqual(cm.exception.errno, errno.EACCES)

        # Editable shared folder allows mkdir
        st_rw = self.vfs.getattr("/Compartilhados comigo/Pasta Editavel")
        self.assertEqual(stat.S_IMODE(st_rw["st_mode"]), 0o755)
        self.vfs.mkdir("/Compartilhados comigo/Pasta Editavel/SubNova", 0o755)
        self.assertIn("SubNova", self.vfs.readdir("/Compartilhados comigo/Pasta Editavel", None))

    def test_shared_drives_mount_and_hydration(self):
        """Shared Drives appear under /Drives compartilhados and hydrate on demand."""
        self.db.upsert_shared_drives(self.acc_id, [
            {
                "id": "drv_eng_01",
                "name": "Engenharia",
                "capabilities": {"canAddChildren": True, "canEdit": True},
            }
        ])
        self.api.drive_files[("drv_eng_01", "drv_eng_01")] = [
            {
                "id": "eng_spec_1",
                "name": "specs.md",
                "mimeType": "text/markdown",
                "parents": ["drv_eng_01"],
                "driveId": "drv_eng_01",
                "size": "42",
                "ownedByMe": False,
                "capabilities": {"canEdit": True, "canRename": True, "canTrash": True},
            }
        ]

        self.assertIn("Drives compartilhados", self.vfs.readdir("/", None))
        self.assertIn("Engenharia", self.vfs.readdir("/Drives compartilhados", None))

        eng_entries = self.vfs.readdir("/Drives compartilhados/Engenharia", None)
        self.assertIn("specs.md", eng_entries)

        st_spec = self.vfs.getattr("/Drives compartilhados/Engenharia/specs.md")
        self.assertEqual(st_spec["st_size"], 42)
        self.assertEqual(
            self.db.get_relative_path("eng_spec_1"),
            "Drives compartilhados/Engenharia/specs.md",
        )

    def test_shortcuts_to_folder_doc_and_binary(self):
        """Google Drive shortcuts transparently traverse folders, open Docs by targetId, and stream binary targets."""
        now = int(time.time())
        self.db.upsert_items_batch([
            # Target shared folder + child
            {
                "id": "target_folder_1",
                "account_id": self.acc_id,
                "name": "Pasta Original",
                "parent_id": "ext_999",
                "mime_type": "application/vnd.google-apps.folder",
                "is_directory": 1,
                "shared_with_me": 1,
                "owned_by_me": 0,
                "modified_time": now,
            },
            {
                "id": "child_in_target",
                "account_id": self.acc_id,
                "name": "plano.txt",
                "parent_id": "target_folder_1",
                "mime_type": "text/plain",
                "is_directory": 0,
                "size": 12,
                "modified_time": now,
            },
            # Shortcut in My Drive pointing to target_folder_1
            {
                "id": "sc_folder_1",
                "account_id": self.acc_id,
                "name": "Atalho Pasta",
                "parent_id": "root",
                "mime_type": "application/vnd.google-apps.shortcut",
                "shortcut_target_id": "target_folder_1",
                "shortcut_target_mime": "application/vnd.google-apps.folder",
                "is_directory": 1,
                "modified_time": now,
            },
            # Shortcut in My Drive pointing to a Google Doc
            {
                "id": "sc_doc_1",
                "account_id": self.acc_id,
                "name": "Ata Reuniao",
                "parent_id": "root",
                "mime_type": "application/vnd.google-apps.shortcut",
                "shortcut_target_id": "real_gdoc_777",
                "shortcut_target_mime": "application/vnd.google-apps.document",
                "is_directory": 0,
                "modified_time": now,
            },
            # Target binary file + shortcut to it
            {
                "id": "target_bin_1",
                "account_id": self.acc_id,
                "name": "arquivo.bin",
                "parent_id": "ext_999",
                "mime_type": "application/octet-stream",
                "is_directory": 0,
                "size": 23,
                "modified_time": now,
            },
            {
                "id": "sc_bin_1",
                "account_id": self.acc_id,
                "name": "AtalhoBinario.bin",
                "parent_id": "root",
                "mime_type": "application/vnd.google-apps.shortcut",
                "shortcut_target_id": "target_bin_1",
                "shortcut_target_mime": "application/octet-stream",
                "is_directory": 0,
                "size": 0,
                "modified_time": now,
            },
        ])

        root_entries = self.vfs.readdir("/", None)
        self.assertIn("Atalho Pasta", root_entries)
        self.assertIn("Ata Reuniao.gdoc", root_entries)
        self.assertIn("AtalhoBinario.bin", root_entries)

        # 1. Folder shortcut traversal
        self.assertIn("plano.txt", self.vfs.readdir("/Atalho Pasta", None))
        st_child = self.vfs.getattr("/Atalho Pasta/plano.txt")
        self.assertEqual(st_child["st_size"], 12)

        # 2. Google Doc shortcut payload uses real targetId
        fh_doc = self.vfs.open("/Ata Reuniao.gdoc", os.O_RDONLY)
        raw_doc = self.vfs.read("/Ata Reuniao.gdoc", 4096, 0, fh_doc)
        payload = json.loads(raw_doc.decode("utf-8"))
        self.assertEqual(payload["doc_id"], "real_gdoc_777")
        self.assertIn("real_gdoc_777", payload["url"])

        # 3. Binary file shortcut streams from target_bin_1
        st_bin = self.vfs.getattr("/AtalhoBinario.bin")
        self.assertEqual(st_bin["st_size"], 23)
        fh_bin = self.vfs.open("/AtalhoBinario.bin", os.O_RDONLY)
        raw_bin = self.vfs.read("/AtalhoBinario.bin", 23, 0, fh_bin)
        self.assertEqual(raw_bin, b"CONTEUDO_BINARIO_ATALHO")

    def test_sync_worker_paginated_shared_and_drives(self):
        """SyncWorker paginates Shared with Me, syncs Shared Drives, and persists capabilities & shortcuts."""
        self.api.shared_pages[None] = {
            "nextPageToken": "page2",
            "files": [
                {
                    "id": "sh_p1",
                    "name": "Doc Pagina 1",
                    "mimeType": "application/vnd.google-apps.document",
                    "shared": True,
                    "ownedByMe": False,
                    "sharingUser": {"displayName": "João", "emailAddress": "joao@empresa.com"},
                    "capabilities": {"canEdit": False, "canRename": False, "canTrash": False},
                    "webViewLink": "https://docs.google.com/document/d/sh_p1/edit",
                }
            ],
        }
        self.api.shared_pages["page2"] = {
            "files": [
                {
                    "id": "sh_p2_sc",
                    "name": "Atalho Compartilhado",
                    "mimeType": "application/vnd.google-apps.shortcut",
                    "shortcutDetails": {
                        "targetId": "tgt_dir_2",
                        "targetMimeType": "application/vnd.google-apps.folder",
                    },
                    "shared": True,
                    "ownedByMe": False,
                }
            ],
        }
        self.api.drives = [{"id": "drv_mkt", "name": "Marketing", "capabilities": {"canAddChildren": False}}]
        self.api.drive_files[("drv_mkt", "drv_mkt")] = [
            {"id": "mkt_1", "name": "BrandBook.pdf", "mimeType": "application/pdf", "parents": ["drv_mkt"], "driveId": "drv_mkt", "size": "500"}
        ]

        worker = SyncWorker(self.db, self.api, self.acc_id, cache_manager=self.cache)
        now = int(time.time())
        worker._sync_shared_with_me(now, max_pages=5)
        worker._sync_shared_drives(now, max_pages=5)

        it1 = self.db.get_item("sh_p1")
        self.assertEqual(it1["shared_with_me"], 1)
        self.assertEqual(it1["can_edit"], 0)
        self.assertIn("joao@empresa.com", it1["sharing_user"])

        it2 = self.db.get_item("sh_p2_sc")
        self.assertEqual(it2["is_directory"], 1)
        self.assertEqual(it2["shortcut_target_id"], "tgt_dir_2")

        drives = self.db.get_shared_drives(self.acc_id)
        self.assertEqual(len(drives), 1)
        self.assertEqual(drives[0]["name"], "Marketing")
        self.assertIsNotNone(self.db.get_item("mkt_1"))

    def test_nautilus_link_builder(self):
        """Nautilus generates /drive/folders/ for directories and /file/d/ for files."""
        from nautilus.google_drive_nautilus import GoogleDriveExtension
        folder_link = GoogleDriveExtension._build_drive_link({"id": "dir123", "is_directory": 1, "web_view_link": ""})
        file_link = GoogleDriveExtension._build_drive_link({"id": "file456", "is_directory": 0, "web_view_link": ""})
        self.assertIn("/drive/folders/dir123", folder_link)
        self.assertIn("/file/d/file456/view", file_link)


if __name__ == "__main__":
    unittest.main(verbosity=2)

