#!/usr/bin/env python3
"""
Google Drive for Linux - Native GTK3 Version History (Revisions) Dialog
Lists historical cloud revisions of a file and lets the user download any revision.
Can be imported or launched standalone:
    python3 ui/revisions_dialog.py <item_id> [account_id]
"""
import os
import sys
import threading
from typing import Optional, Dict, Any, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, GLib, Pango
    HAS_GTK = True
except Exception:
    HAS_GTK = False


def _fmt_size(size_val) -> str:
    try:
        n = int(size_val or 0)
    except (ValueError, TypeError):
        return "-"
    if n <= 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n:.1f} GB"


if HAS_GTK:
    class RevisionsDialog(Gtk.Dialog):
        def __init__(self, parent, api, item_id: str, item_name: str = ""):
            super().__init__(
                title=f"Histórico de versões — {item_name or item_id}",
                transient_for=parent,
                flags=0,
            )
            self.api = api
            self.item_id = item_id
            self.item_name = item_name or item_id

            self.set_default_size(560, 420)
            box = self.get_content_area()
            box.set_spacing(10)
            box.set_margin_top(16)
            box.set_margin_bottom(16)
            box.set_margin_start(18)
            box.set_margin_end(18)

            lbl_title = Gtk.Label()
            lbl_title.set_markup(
                f"<span size='large' weight='bold'>🕒 Histórico de versões: {GLib.markup_escape_text(self.item_name)}</span>"
            )
            lbl_title.set_alignment(0, 0.5)
            lbl_title.set_ellipsize(Pango.EllipsizeMode.END)
            box.pack_start(lbl_title, False, False, 0)

            self.status_lbl = Gtk.Label(label="Carregando versões na nuvem...")
            self.status_lbl.set_alignment(0, 0.5)
            box.pack_start(self.status_lbl, False, False, 0)

            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_vexpand(True)
            self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            scroll.add(self.list_box)
            box.pack_start(scroll, True, True, 0)

            footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            btn_refresh = Gtk.Button(label="🔄 Atualizar")
            btn_refresh.connect("clicked", lambda _: self._load_async())
            footer.pack_start(btn_refresh, False, False, 0)

            btn_close = Gtk.Button(label="Fechar")
            btn_close.connect("clicked", lambda _: self.response(Gtk.ResponseType.CLOSE))
            footer.pack_end(btn_close, False, False, 0)
            box.pack_start(footer, False, False, 4)

            self._destroyed = False
            self.connect("destroy", lambda _: setattr(self, "_destroyed", True))
            self.show_all()
            self._load_async()

        def _set_status(self, msg: str, color: str = "#1a73e8"):
            if self._destroyed:
                return False
            self.status_lbl.set_markup(f"<span foreground='{color}'>{GLib.markup_escape_text(msg)}</span>")
            return False

        def _load_async(self):
            if self._destroyed:
                return
            self._set_status("Carregando versões na nuvem...")

            def _fetch():
                try:
                    revs = self.api.list_revisions(self.item_id)
                    GLib.idle_add(self._render, revs)
                except Exception as e:
                    GLib.idle_add(self._set_status, f"❌ Erro ao carregar versões: {e}", "#c62828")

            threading.Thread(target=_fetch, daemon=True).start()

        def _render(self, revs: List[Dict[str, Any]]):
            if self._destroyed:
                return False
            for ch in self.list_box.get_children():
                self.list_box.remove(ch)

            if not revs:
                lbl = Gtk.Label(label="Nenhuma revisão disponível (pastas e alguns Google Docs não expõem revisões binárias).")
                lbl.set_line_wrap(True)
                lbl.set_opacity(0.75)
                self.list_box.pack_start(lbl, False, False, 10)
                self._set_status("0 revisões encontradas.", "#666666")
                self.list_box.show_all()
                return False

            for idx, r in enumerate(reversed(revs), start=1):
                frame = Gtk.Frame()
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                row.set_margin_top(8)
                row.set_margin_bottom(8)
                row.set_margin_start(12)
                row.set_margin_end(12)

                rev_id = r.get("id", "")
                mod_time = (r.get("modifiedTime") or "").replace("T", " ").replace("Z", " UTC")
                who = (r.get("lastModifyingUser") or {}).get("displayName") or (r.get("lastModifyingUser") or {}).get("emailAddress") or "-"
                sz = _fmt_size(r.get("size"))

                info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                lbl_main = Gtk.Label()
                tag = " (Atual)" if idx == 1 else ""
                lbl_main.set_markup(f"<b>Revisão #{GLib.markup_escape_text(str(rev_id))}{tag}</b>  •  {GLib.markup_escape_text(mod_time)}")
                lbl_main.set_alignment(0, 0.5)
                info.pack_start(lbl_main, False, False, 0)

                lbl_sub = Gtk.Label(label=f"Tamanho: {sz}  •  Autor: {who}")
                lbl_sub.set_alignment(0, 0.5)
                lbl_sub.set_opacity(0.75)
                info.pack_start(lbl_sub, False, False, 0)
                row.pack_start(info, True, True, 0)

                btn_dl = Gtk.Button(label="⬇️ Baixar")
                btn_dl.connect("clicked", lambda _, rid=rev_id: self._on_download(rid))
                row.pack_end(btn_dl, False, False, 0)

                frame.add(row)
                self.list_box.pack_start(frame, False, False, 2)

            self._set_status(f"{len(revs)} revisão(ões) encontrada(s).", "#2e7d32")
            self.list_box.show_all()
            return False

        def _on_download(self, rev_id: str):
            chooser = Gtk.FileChooserDialog(
                title="Salvar revisão como...",
                parent=self,
                action=Gtk.FileChooserAction.SAVE,
            )
            chooser.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
            base, ext = os.path.splitext(self.item_name)
            chooser.set_current_name(f"{base}_rev_{rev_id}{ext}")
            try:
                resp = chooser.run()
                dest = chooser.get_filename() if resp == Gtk.ResponseType.OK else None
            finally:
                chooser.destroy()
            if not dest:
                return

            self._set_status(f"Baixando revisão #{rev_id}...")

            def _do():
                ok = False
                err = None
                try:
                    ok = self.api.download_revision(self.item_id, rev_id, dest)
                except Exception as e:
                    err = str(e)
                msg = f"✅ Revisão salva em: {dest}" if ok else f"❌ Falha ao baixar revisão #{rev_id}{f' ({err})' if err else ''}."
                GLib.idle_add(self._set_status, msg, "#2e7d32" if ok else "#c62828")

            threading.Thread(target=_do, daemon=True).start()


def launch_standalone(item_id: str, account_id: Optional[str] = None):
    if not HAS_GTK:
        print("GTK3 não disponível neste ambiente.")
        sys.exit(1)
    from core.db import MetadataDB
    from core.auth import AuthManager
    from core.api import DriveAPI

    db = MetadataDB()
    accounts = db.get_accounts()
    if not accounts:
        print("Nenhuma conta conectada.")
        sys.exit(1)
    acc_id = account_id or accounts[0]["account_id"]
    item = db.get_item(item_id) or {}
    api = DriveAPI(AuthManager(), acc_id)
    dlg = RevisionsDialog(None, api, item_id=item_id, item_name=item.get("name", item_id))
    dlg.run()
    dlg.destroy()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Uso: python3 ui/revisions_dialog.py <ITEM_ID> [ACCOUNT_ID]")
        sys.exit(1)
    launch_standalone(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)

