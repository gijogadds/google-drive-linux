"""
Google Drive for Linux - GNOME Nautilus File Manager Extension
Adds context menu actions ("Copiar link", "Ver na Web", "Tornar disponível offline")
to Nautilus (GNOME Files) without UI redraw loops.
"""
import os
import urllib.parse
import sqlite3
import subprocess

try:
    from gi.repository import Nautilus, GObject
    HAS_NAUTILUS = True
except (ValueError, ImportError):
    HAS_NAUTILUS = False
    # Mock for testing in non-GNOME environments
    class GObject:
        class GObject:
            pass
    class Nautilus:
        class MenuProvider:
            pass
        class MenuItem:
            def __init__(self, **kwargs):
                pass
        class Menu:
            def append_item(self, item):
                pass

METADATA_DB_PATH = os.path.expanduser("~/.config/google-drive-linux/metadata.db")
CONFIG_PATH = os.path.expanduser("~/.config/google-drive-linux/config.json")
DEFAULT_MOUNT_POINT = os.path.expanduser("~/GoogleDrive")


def get_mount_account_map() -> dict:
    """Return {mount_path: account_id} for all configured accounts."""
    mapping = {}
    if os.path.exists(CONFIG_PATH):
        try:
            import json
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                acc_mounts = data.get("account_mounts") or {}
                for acc_id, mp in acc_mounts.items():
                    if mp:
                        mapping[os.path.abspath(os.path.expanduser(mp)).rstrip("/")] = acc_id
                custom_mount = data.get("mount_point")
                if custom_mount:
                    cm = os.path.abspath(os.path.expanduser(custom_mount)).rstrip("/")
                    if cm not in mapping:
                        mapping[cm] = data.get("active_account_id") or ""
        except Exception:
            pass
    if not mapping:
        mapping[os.path.abspath(DEFAULT_MOUNT_POINT).rstrip("/")] = ""
    return mapping


def get_active_mount_points() -> list:
    """Read all active account mount points, supporting custom paths, multi-accounts, and external HDs."""
    return list(get_mount_account_map().keys())


class GoogleDriveExtension(GObject.GObject, Nautilus.MenuProvider):
    def __init__(self):
        super().__init__()

    def _match_mount_and_account(self, local_path: str):
        mapping = get_mount_account_map()
        for mp in sorted(mapping.keys(), key=len, reverse=True):
            if local_path == mp or local_path.startswith(mp + "/"):
                return mp, mapping[mp]
        return None, ""

    def _match_mount_point(self, local_path: str):
        mp, _ = self._match_mount_and_account(local_path)
        return mp

    def _is_gdrive_path(self, local_path: str) -> bool:
        return self._match_mount_point(local_path) is not None

    @staticmethod
    def _strip_virtual_ext(name: str) -> str:
        for ext in (".gdoc", ".gsheet", ".gslides", ".gform"):
            if name.endswith(ext):
                return name[:-len(ext)]
        return name

    def _get_item_status(self, file_path: str):
        """Resolve full relative path inside the Drive mount to its exact SQLite metadata row."""
        if not os.path.exists(METADATA_DB_PATH):
            return None
        conn = None
        try:
            conn = sqlite3.connect(f"file:{METADATA_DB_PATH}?mode=ro", uri=True, timeout=1.0)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()

            mp, acc_id = self._match_mount_and_account(file_path)
            rel = file_path[len(mp):].strip("/") if mp else os.path.basename(file_path)
            parts = [p for p in rel.split("/") if p]
            if not parts:
                return None

            row = None
            current_parent = "root"
            start_idx = 0

            if parts[0] == "Compartilhados comigo":
                if len(parts) == 1:
                    return None
                first_name = self._strip_virtual_ext(parts[1])
                if acc_id:
                    c.execute(
                        "SELECT * FROM items WHERE name = ? AND account_id = ? AND is_trashed = 0 "
                        "AND (shared_with_me = 1 OR parent_id = '__shared__' OR (is_shared = 1 AND owned_by_me = 0)) "
                        "ORDER BY is_directory DESC LIMIT 1",
                        (first_name, acc_id),
                    )
                else:
                    c.execute(
                        "SELECT * FROM items WHERE name = ? AND is_trashed = 0 "
                        "AND (shared_with_me = 1 OR parent_id = '__shared__' OR (is_shared = 1 AND owned_by_me = 0)) "
                        "ORDER BY is_directory DESC LIMIT 1",
                        (first_name,),
                    )
                row = c.fetchone()
                if not row:
                    return None
                current_parent = (row["shortcut_target_id"] or row["id"]) if row["mime_type"] == "application/vnd.google-apps.shortcut" else row["id"]
                start_idx = 2
            elif parts[0] == "Drives compartilhados":
                if len(parts) < 2:
                    return None
                if acc_id:
                    c.execute("SELECT id, name FROM shared_drives WHERE name = ? AND account_id = ? LIMIT 1", (parts[1], acc_id))
                else:
                    c.execute("SELECT id, name FROM shared_drives WHERE name = ? LIMIT 1", (parts[1],))
                drow = c.fetchone()
                if not drow:
                    return None
                if len(parts) == 2:
                    return {
                        "id": drow["id"],
                        "sync_status": "online_only",
                        "is_pinned": 0,
                        "is_directory": 1,
                        "web_view_link": f"https://drive.google.com/drive/folders/{drow['id']}",
                        "shared_with_me": 0,
                        "drive_id": drow["id"],
                        "shortcut_target_id": "",
                    }
                current_parent = drow["id"]
                start_idx = 2

            for seg in parts[start_idx:]:
                clean_seg = self._strip_virtual_ext(seg)
                if acc_id:
                    c.execute(
                        "SELECT * FROM items WHERE parent_id = ? AND name = ? AND account_id = ? AND is_trashed = 0 LIMIT 1",
                        (current_parent, clean_seg, acc_id),
                    )
                else:
                    c.execute(
                        "SELECT * FROM items WHERE parent_id = ? AND name = ? AND is_trashed = 0 LIMIT 1",
                        (current_parent, clean_seg),
                    )
                row = c.fetchone()
                if not row and clean_seg != seg:
                    if acc_id:
                        c.execute(
                            "SELECT * FROM items WHERE parent_id = ? AND name = ? AND account_id = ? AND is_trashed = 0 LIMIT 1",
                            (current_parent, seg, acc_id),
                        )
                    else:
                        c.execute(
                            "SELECT * FROM items WHERE parent_id = ? AND name = ? AND is_trashed = 0 LIMIT 1",
                            (current_parent, seg),
                        )
                    row = c.fetchone()
                if not row:
                    break
                current_parent = (row["shortcut_target_id"] or row["id"]) if row["mime_type"] == "application/vnd.google-apps.shortcut" else row["id"]

            if not row:
                # Safe fallback by basename scoped to account_id when available
                filename = self._strip_virtual_ext(os.path.basename(file_path))
                if acc_id:
                    c.execute("SELECT * FROM items WHERE name = ? AND account_id = ? AND is_trashed = 0 LIMIT 1", (filename, acc_id))
                else:
                    c.execute("SELECT * FROM items WHERE name = ? AND is_trashed = 0 LIMIT 1", (filename,))
                row = c.fetchone()

            return dict(row) if row else None
        except Exception:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # --- MenuProvider: Right Click Context Menu ---
    def get_file_items(self, *args):
        # Support both nautilus 3 and nautilus 4 calling signatures
        files = args[-1]
        if not files or len(files) == 0:
            return []

        first_file = files[0]
        if first_file.get_uri_scheme() != "file":
            return []

        local_path = urllib.parse.unquote(first_file.get_uri()[7:])
        if not self._is_gdrive_path(local_path):
            return []

        top_menu_item = Nautilus.MenuItem(
            name="GoogleDrive::TopMenu",
            label="Google Drive",
            tip="Opções do Google Drive"
        )

        sub_menu = Nautilus.Menu()
        top_menu_item.set_submenu(sub_menu)

        # 1. Copy Link
        item_copy = Nautilus.MenuItem(
            name="GoogleDrive::CopyLink",
            label="Copiar link do Google Drive",
            tip="Copia o link para compartilhar"
        )
        item_copy.connect("activate", self._menu_copy_link, local_path)
        sub_menu.append_item(item_copy)

        # 2. View on Web
        item_web = Nautilus.MenuItem(
            name="GoogleDrive::ViewWeb",
            label="Ver no Google Drive na Web",
            tip="Abre o arquivo ou pasta no navegador"
        )
        item_web.connect("activate", self._menu_open_web, local_path)
        sub_menu.append_item(item_web)

        # 3. Add Shortcut to My Drive (especially useful for Shared with Me & Shared Drives)
        item_shortcut = Nautilus.MenuItem(
            name="GoogleDrive::AddShortcut",
            label="Adicionar atalho ao Meu Drive",
            tip="Cria um atalho deste item na raiz do seu Meu Drive"
        )
        item_shortcut.connect("activate", self._menu_add_shortcut, local_path)
        sub_menu.append_item(item_shortcut)

        # 4. Manage Sharing & Permissions (Native GTK3 Dialog)
        item_manage = Nautilus.MenuItem(
            name="GoogleDrive::ManageSharing",
            label="Compartilhar / Gerenciar permissões...",
            tip="Abre a janela gráfica para convidar pessoas e gerenciar acesso por link"
        )
        item_manage.connect("activate", self._menu_manage_sharing, local_path)
        sub_menu.append_item(item_manage)

        # 5. Share publicly via link (reader)
        item_share = Nautilus.MenuItem(
            name="GoogleDrive::ShareAnyone",
            label="Compartilhar (qualquer pessoa com o link)",
            tip="Ativa acesso de leitura por link e copia o URL"
        )
        item_share.connect("activate", self._menu_share_anyone, local_path)
        sub_menu.append_item(item_share)

        # 6. Version History (Revisions)
        item_revs = Nautilus.MenuItem(
            name="GoogleDrive::Revisions",
            label="Histórico de versões...",
            tip="Visualiza e baixa versões anteriores deste arquivo na nuvem"
        )
        item_revs.connect("activate", self._menu_revisions, local_path)
        sub_menu.append_item(item_revs)

        # 7. Offline Pin
        item_pin = Nautilus.MenuItem(
            name="GoogleDrive::MakeOffline",
            label="Tornar disponível offline",
            tip="Mantém uma cópia física baixada"
        )
        item_pin.connect("activate", self._menu_pin_offline, local_path)
        sub_menu.append_item(item_pin)

        return [top_menu_item]

    @staticmethod
    def _build_drive_link(row: dict) -> str:
        wlink = (row.get("web_view_link") or "").strip()
        if wlink:
            return wlink
        eff_id = row.get("shortcut_target_id") or row["id"]
        if row.get("is_directory"):
            return f"https://drive.google.com/drive/folders/{eff_id}?usp=sharing"
        return f"https://drive.google.com/file/d/{eff_id}/view?usp=sharing"

    @staticmethod
    def _spawn_detached(cmd):
        """Spawn subprocess without blocking Nautilus and reap it in a daemon thread (no zombies)."""
        import threading as _th
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            _th.Thread(target=proc.wait, daemon=True).start()
        except Exception:
            pass

    @staticmethod
    def _copy_to_clipboard(text: str):
        """Copy text to clipboard off the Nautilus main thread with short timeout so Nautilus never freezes."""
        import threading as _th

        def _do():
            cmds = [["wl-copy"], ["xclip", "-selection", "clipboard"]] if os.environ.get("WAYLAND_DISPLAY") else [["xclip", "-selection", "clipboard"], ["wl-copy"]]
            for cmd in cmds:
                try:
                    res = subprocess.run(cmd, input=text.encode("utf-8"), check=False, timeout=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if res.returncode == 0:
                        return
                except Exception:
                    pass

        _th.Thread(target=_do, daemon=True).start()

    @staticmethod
    def _find_gdrive_cli() -> str:
        candidates = [
            "/usr/local/bin/gdrive-cli",
            os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "gdrive-cli"),
        ]
        for c in candidates:
            if os.path.exists(c):
                return c
        return "gdrive-cli"

    def _menu_copy_link(self, menu, path):
        row = self._get_item_status(path)
        if row:
            self._copy_to_clipboard(self._build_drive_link(row))

    def _menu_open_web(self, menu, path):
        row = self._get_item_status(path)
        if row:
            self._spawn_detached(["xdg-open", self._build_drive_link(row)])

    def _menu_add_shortcut(self, menu, path):
        row = self._get_item_status(path)
        if row:
            _, acc_id = self._match_mount_and_account(path)
            acc_id = acc_id or row.get("account_id", "")
            target_id = row.get("shortcut_target_id") or row["id"]
            cli = self._find_gdrive_cli()
            cmd = [cli, "shared", "shortcut", target_id]
            if acc_id:
                cmd.extend(["--account", acc_id])
            self._spawn_detached(cmd)

    def _menu_manage_sharing(self, menu, path):
        row = self._get_item_status(path)
        if row:
            _, acc_id = self._match_mount_and_account(path)
            acc_id = acc_id or row.get("account_id", "")
            item_id = row.get("shortcut_target_id") or row["id"]
            for dlg_path in (
                "/opt/google-drive-linux/ui/share_dialog.py",
                os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "ui", "share_dialog.py"),
            ):
                if os.path.exists(dlg_path):
                    cmd = ["python3", dlg_path, item_id]
                    if acc_id:
                        cmd.append(acc_id)
                    self._spawn_detached(cmd)
                    return

    def _menu_revisions(self, menu, path):
        row = self._get_item_status(path)
        if row:
            _, acc_id = self._match_mount_and_account(path)
            acc_id = acc_id or row.get("account_id", "")
            item_id = row.get("shortcut_target_id") or row["id"]
            for dlg_path in (
                "/opt/google-drive-linux/ui/revisions_dialog.py",
                os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "ui", "revisions_dialog.py"),
            ):
                if os.path.exists(dlg_path):
                    cmd = ["python3", dlg_path, item_id]
                    if acc_id:
                        cmd.append(acc_id)
                    self._spawn_detached(cmd)
                    return

    def _menu_share_anyone(self, menu, path):
        row = self._get_item_status(path)
        if row:
            import threading as _th
            _, acc_id = self._match_mount_and_account(path)
            acc_id = acc_id or row.get("account_id", "")
            item_id = row.get("shortcut_target_id") or row["id"]
            cli = self._find_gdrive_cli()
            cmd = [cli, "shared", "share", item_id, "--anyone", "--role", "reader"]
            if acc_id:
                cmd.extend(["--account", acc_id])
            link = self._build_drive_link(row)

            def _do():
                try:
                    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                    if res.returncode == 0:
                        self._copy_to_clipboard(link)
                except Exception:
                    pass

            _th.Thread(target=_do, daemon=True).start()

    def _menu_pin_offline(self, menu, path):
        row = self._get_item_status(path)
        if row:
            import threading as _th
            item_id = row["id"]

            def _do():
                if not os.path.exists(METADATA_DB_PATH):
                    return
                conn = None
                try:
                    conn = sqlite3.connect(METADATA_DB_PATH, timeout=5.0)
                    conn.execute("UPDATE items SET is_pinned = 1 WHERE id = ?", (item_id,))
                    conn.commit()
                except Exception:
                    pass
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass

            _th.Thread(target=_do, daemon=True).start()
