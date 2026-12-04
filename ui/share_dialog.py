#!/usr/bin/env python3
"""
Google Drive for Linux - Native GTK3 Share & Permissions Dialog
Allows adding people by email, changing roles (reader/commenter/writer),
toggling 'Anyone with link' access, copying links, and revoking permissions.
Can be imported into the main GTK app or invoked standalone:
    python3 ui/share_dialog.py <item_id> [account_id]
"""
import os
import sys
import subprocess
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


ROLE_LABELS = {
    "reader": "Leitor",
    "commenter": "Comentador",
    "writer": "Editor",
    "organizer": "Administrador",
    "fileOrganizer": "Gerente de conteúdo",
    "owner": "Proprietário",
}


def copy_to_clipboard(text: str) -> bool:
    if HAS_GTK:
        try:
            from gi.repository import Gdk
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(text, -1)
            cb.store()
            return True
        except Exception:
            pass
    cmds = [["wl-copy"], ["xclip", "-selection", "clipboard"]] if os.environ.get("WAYLAND_DISPLAY") else [["xclip", "-selection", "clipboard"], ["wl-copy"]]
    for cmd in cmds:
        try:
            res = subprocess.run(cmd, input=text.encode("utf-8"), check=False, timeout=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res.returncode == 0:
                return True
        except Exception:
            pass
    return False


if HAS_GTK:
    class ShareDialog(Gtk.Dialog):
        def __init__(
            self,
            parent,
            api,
            item_id: str,
            item_name: str = "",
            is_directory: bool = False,
            web_view_link: str = "",
        ):
            super().__init__(
                title=f"Compartilhar '{item_name or item_id}'",
                transient_for=parent,
                flags=0,
            )
            self.api = api
            self.item_id = item_id
            self.item_name = item_name or item_id
            self.is_directory = is_directory
            self.web_view_link = web_view_link or (
                f"https://drive.google.com/drive/folders/{item_id}?usp=sharing"
                if is_directory
                else f"https://drive.google.com/file/d/{item_id}/view?usp=sharing"
            )
            self._anyone_perm_id: Optional[str] = None
            self._destroyed = False
            self.connect("destroy", lambda _: setattr(self, "_destroyed", True))

            self.set_default_size(540, 460)
            box = self.get_content_area()
            box.set_spacing(12)
            box.set_margin_top(16)
            box.set_margin_bottom(16)
            box.set_margin_start(18)
            box.set_margin_end(18)

            # Title
            icon = "📁" if is_directory else "📄"
            lbl_title = Gtk.Label()
            lbl_title.set_markup(
                f"<span size='large' weight='bold'>{icon} Compartilhar \"{GLib.markup_escape_text(self.item_name)}\"</span>"
            )
            lbl_title.set_alignment(0, 0.5)
            lbl_title.set_ellipsize(Pango.EllipsizeMode.END)
            box.pack_start(lbl_title, False, False, 0)

            # Add person row
            add_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.email_entry = Gtk.Entry()
            self.email_entry.set_placeholder_text("Adicionar pessoa por e-mail (ex: nome@empresa.com)")
            self.email_entry.set_hexpand(True)
            add_row.pack_start(self.email_entry, True, True, 0)

            self.role_combo = Gtk.ComboBoxText()
            self.role_combo.append("reader", "Leitor")
            self.role_combo.append("commenter", "Comentador")
            self.role_combo.append("writer", "Editor")
            self.role_combo.set_active_id("reader")
            add_row.pack_start(self.role_combo, False, False, 0)

            self.btn_invite = Gtk.Button(label="Convidar")
            self.btn_invite.connect("clicked", lambda _: self._on_invite())
            add_row.pack_start(self.btn_invite, False, False, 0)
            box.pack_start(add_row, False, False, 0)

            # Status / feedback
            self.status_lbl = Gtk.Label(label="Carregando permissões...")
            self.status_lbl.set_alignment(0, 0.5)
            box.pack_start(self.status_lbl, False, False, 0)

            # People with access list
            lbl_people = Gtk.Label()
            lbl_people.set_markup("<b>Pessoas com acesso</b>")
            lbl_people.set_alignment(0, 0.5)
            box.pack_start(lbl_people, False, False, 0)

            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_vexpand(True)
            self.perms_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            scroll.add(self.perms_box)
            box.pack_start(scroll, True, True, 0)

            box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 4)

            # General Access (Anyone with link)
            gen_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            lbl_gen = Gtk.Label()
            lbl_gen.set_markup("<b>Acesso geral (Link):</b>")
            gen_row.pack_start(lbl_gen, False, False, 0)

            self.anyone_combo = Gtk.ComboBoxText()
            self.anyone_combo.append("restricted", "🔒 Restrito")
            self.anyone_combo.append("reader", "🌐 Qualquer pessoa com o link (Leitor)")
            self.anyone_combo.append("writer", "🌐 Qualquer pessoa com o link (Editor)")
            self.anyone_combo.set_active_id("restricted")
            self._anyone_handler = self.anyone_combo.connect("changed", self._on_anyone_changed)
            gen_row.pack_start(self.anyone_combo, True, True, 0)
            box.pack_start(gen_row, False, False, 0)

            # Bottom buttons
            footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            btn_copy = Gtk.Button(label="📋 Copiar link")
            btn_copy.connect("clicked", lambda _: self._on_copy_link())
            footer.pack_start(btn_copy, False, False, 0)

            btn_close = Gtk.Button(label="Concluído")
            btn_close.connect("clicked", lambda _: self.response(Gtk.ResponseType.CLOSE))
            footer.pack_end(btn_close, False, False, 0)
            box.pack_start(footer, False, False, 4)

            self.show_all()
            self._reload_permissions_async()

        def _set_status(self, msg: str, color: str = "#1a73e8"):
            if self._destroyed:
                return False
            self.status_lbl.set_markup(f"<span foreground='{color}'>{GLib.markup_escape_text(msg)}</span>")
            return False

        def _on_copy_link(self):
            ok = copy_to_clipboard(self.web_view_link)
            if ok:
                self._set_status("✅ Link copiado para a área de transferência!", "#2e7d32")
            else:
                self._set_status("⚠️ Não foi possível copiar para a área de transferência.", "#e65100")

        def _reload_permissions_async(self):
            if self._destroyed:
                return False
            self._set_status("Carregando permissões...")

            def _fetch():
                try:
                    perms = self.api.list_permissions(self.item_id)
                    GLib.idle_add(self._render_permissions, perms)
                except Exception as e:
                    GLib.idle_add(self._set_status, f"❌ Erro ao carregar permissões: {e}", "#c62828")

            threading.Thread(target=_fetch, daemon=True).start()
            return False

        def _render_permissions(self, perms: List[Dict[str, Any]]):
            if self._destroyed:
                return False
            for ch in self.perms_box.get_children():
                self.perms_box.remove(ch)

            self._anyone_perm_id = None
            anyone_role = "restricted"

            for p in perms:
                ptype = p.get("type", "")
                prole = p.get("role", "reader")
                pid = p.get("id", "")
                if ptype == "anyone":
                    self._anyone_perm_id = pid
                    anyone_role = "writer" if prole == "writer" else "reader"
                    continue

                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                who = p.get("displayName") or p.get("emailAddress") or p.get("domain") or ptype
                email = p.get("emailAddress") or ""
                label_txt = f"{who} ({email})" if email and email != who else who
                lbl = Gtk.Label(label=label_txt)
                lbl.set_alignment(0, 0.5)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                row.pack_start(lbl, True, True, 0)

                if prole == "owner":
                    lbl_o = Gtk.Label()
                    lbl_o.set_markup("<i>Proprietário</i>")
                    row.pack_end(lbl_o, False, False, 4)
                else:
                    cb = Gtk.ComboBoxText()
                    for rk in ("reader", "commenter", "writer"):
                        cb.append(rk, ROLE_LABELS[rk])
                    cb.set_active_id(prole if prole in ("reader", "commenter", "writer") else "reader")
                    cb.connect("changed", lambda w, perm_id=pid: self._on_change_role(perm_id, w.get_active_id()))
                    row.pack_end(cb, False, False, 0)

                    btn_del = Gtk.Button(label="✕")
                    btn_del.set_tooltip_text("Remover acesso")
                    btn_del.connect("clicked", lambda _, perm_id=pid: self._on_revoke(perm_id))
                    row.pack_end(btn_del, False, False, 0)

                self.perms_box.pack_start(row, False, False, 2)

            self.anyone_combo.handler_block(self._anyone_handler)
            self.anyone_combo.set_active_id(anyone_role)
            self.anyone_combo.handler_unblock(self._anyone_handler)

            self.perms_box.show_all()
            self._set_status(f"{len(perms)} permissão(ões) carregada(s).", "#2e7d32")
            return False

        def _on_invite(self):
            email = (self.email_entry.get_text() or "").strip()
            if not email or "@" not in email:
                self._set_status("Informe um endereço de e-mail válido.", "#c62828")
                return
            role = self.role_combo.get_active_id() or "reader"
            self.btn_invite.set_sensitive(False)
            self._set_status(f"Compartilhando com {email}...")

            def _do():
                res = None
                err = None
                try:
                    res = self.api.create_permission(self.item_id, role=role, perm_type="user", email_address=email)
                except Exception as e:
                    err = str(e)

                def _done():
                    if self._destroyed:
                        return False
                    self.btn_invite.set_sensitive(True)
                    if res and res.get("id"):
                        self.email_entry.set_text("")
                        self._set_status(f"✅ Acesso concedido para {email}.", "#2e7d32")
                        self._reload_permissions_async()
                    else:
                        detail = f" ({err})" if err else ""
                        self._set_status(f"❌ Falha ao compartilhar com {email}{detail}.", "#c62828")
                    return False
                GLib.idle_add(_done)

            threading.Thread(target=_do, daemon=True).start()

        def _on_change_role(self, perm_id: str, new_role: str):
            if not perm_id or not new_role:
                return
            self._set_status("Atualizando papel...")

            def _do():
                res = None
                try:
                    res = self.api.update_permission(self.item_id, perm_id, new_role)
                except Exception:
                    res = None
                GLib.idle_add(
                    self._set_status,
                    "✅ Permissão atualizada." if res else "❌ Falha ao atualizar permissão.",
                    "#2e7d32" if res else "#c62828",
                )

            threading.Thread(target=_do, daemon=True).start()

        def _on_revoke(self, perm_id: str):
            self._set_status("Removendo acesso...")

            def _do():
                ok = False
                try:
                    ok = self.api.delete_permission(self.item_id, perm_id)
                except Exception:
                    ok = False

                def _done():
                    if self._destroyed:
                        return False
                    if ok:
                        self._set_status("✅ Acesso revogado.", "#2e7d32")
                        self._reload_permissions_async()
                    else:
                        self._set_status("❌ Falha ao revogar acesso.", "#c62828")
                    return False
                GLib.idle_add(_done)

            threading.Thread(target=_do, daemon=True).start()

        def _on_anyone_changed(self, combo):
            mode = combo.get_active_id()
            perm_id = self._anyone_perm_id
            self.anyone_combo.set_sensitive(False)
            self._set_status("Atualizando acesso por link...")

            def _do():
                ok = True
                try:
                    if mode == "restricted":
                        if perm_id:
                            ok = bool(self.api.delete_permission(self.item_id, perm_id))
                    else:
                        if perm_id:
                            ok = bool(self.api.update_permission(self.item_id, perm_id, mode))
                        else:
                            ok = bool(self.api.create_permission(self.item_id, role=mode, perm_type="anyone"))
                except Exception:
                    ok = False

                def _done():
                    if self._destroyed:
                        return False
                    self.anyone_combo.set_sensitive(True)
                    if not ok:
                        self._set_status("❌ Falha ao atualizar acesso por link.", "#c62828")
                    self._reload_permissions_async()
                    return False
                GLib.idle_add(_done)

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
    dlg = ShareDialog(
        None,
        api,
        item_id=item_id,
        item_name=item.get("name", item_id),
        is_directory=bool(item.get("is_directory")),
        web_view_link=item.get("web_view_link", ""),
    )
    dlg.run()
    dlg.destroy()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Uso: python3 ui/share_dialog.py <ITEM_ID> [ACCOUNT_ID]")
        sys.exit(1)
    launch_standalone(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)

