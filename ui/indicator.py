"""
Google Drive for Linux - Desktop System Tray Indicator
Integrates with Ubuntu GNOME and KDE using AyatanaAppIndicator3 / GTK3.
"""
import os
import sys
import threading
import webbrowser
import subprocess
from typing import Optional, Any

# Graceful import of GTK and AppIndicator
try:
    import gi
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator3
    except (ValueError, ImportError):
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3
    from gi.repository import Gtk, Gdk, GLib
    HAS_GTK = True
except Exception:
    HAS_GTK = False


def _has_display() -> bool:
    if not HAS_GTK:
        return False
    try:
        return Gdk.Display.get_default() is not None
    except Exception:
        return False


class DriveTrayIndicator:
    def __init__(self, config: dict, db, sync_worker, omaha_updater, github_updater=None, on_open_settings=None, on_open_home=None, on_quit=None):
        self.config = config
        self.db = db
        self.sync_worker = sync_worker
        self.updater = omaha_updater
        self.github_updater = github_updater
        self.on_open_settings = on_open_settings
        self.on_open_home = on_open_home
        self.on_quit = on_quit
        self.indicator = None
        self.menu = None
        self.status_item = None
        self.pause_item = None
        self._last_account_emails = None
        self._last_paused_state = None
        self._gui_active = False

        assets_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "icons")
        self.icon_active = os.path.join(assets_dir, "drive_logo_24px.svg")
        self.icon_syncing = os.path.join(assets_dir, "drive_logo_grey_20px.svg")

        if _has_display():
            self._init_indicator()
        elif HAS_GTK:
            print("[Tray] Display gráfico ainda não disponível; executando em modo daemon sem bandeja.")

    def _init_indicator(self):
        try:
            icon_path = self.icon_active if os.path.exists(self.icon_active) else "google-drive"
            self.indicator = AppIndicator3.Indicator.new(
                "google-drive-linux",
                icon_path,
                AppIndicator3.IndicatorCategory.APPLICATION_STATUS
            )
            self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self._gui_active = True
            self.update_menu()

            # Update status text in place without replacing the menu object (prevents menu blinking)
            GLib.timeout_add_seconds(3, self._on_timer_tick)
        except Exception as e:
            print(f"[Tray] Aviso ao inicializar ícone da bandeja: {e}")
            self._gui_active = False

    def _on_timer_tick(self):
        if not HAS_GTK or self.menu is None:
            return True
        try:
            accounts = self.db.get_accounts()
            current_emails = tuple(a.get("email", "") for a in accounts)
            is_paused = bool(self.sync_worker and self.sync_worker.paused)

            # Rebuild menu structure only if connected accounts list changed
            if current_emails != self._last_account_emails:
                self.update_menu()
                return True

            # Update status label in place (no flicker!)
            activity = self.sync_worker.current_activity if self.sync_worker else "Pronto"
            new_status_text = f"Status: {activity}"
            if self.status_item and self.status_item.get_label() != new_status_text:
                self.status_item.set_label(new_status_text)

            # Update pause/resume label in place if state changed
            if self.pause_item and is_paused != self._last_paused_state:
                self._last_paused_state = is_paused
                self.pause_item.set_label("▶️ Retomar Sincronização" if is_paused else "⏸️ Pausar Sincronização")
        except Exception:
            pass
        return True

    def update_menu(self):
        if not self._gui_active or self.indicator is None:
            return

        menu = Gtk.Menu()

        # 1. Accounts Header
        accounts = self.db.get_accounts()
        self._last_account_emails = tuple(a.get("email", "") for a in accounts)
        if accounts:
            for acc in accounts:
                acc_item = Gtk.MenuItem(label=f"👤 {acc.get('email', 'Conta Conectada')}")
                acc_item.set_sensitive(False)
                menu.append(acc_item)
        else:
            login_item = Gtk.MenuItem(label="➕ Conectar Conta Google...")
            login_item.connect("activate", self._on_login_click)
            menu.append(login_item)

        # 2. Sync Status
        activity = self.sync_worker.current_activity if self.sync_worker else "Pronto"
        self.status_item = Gtk.MenuItem(label=f"Status: {activity}")
        self.status_item.set_sensitive(False)
        menu.append(self.status_item)

        menu.append(Gtk.SeparatorMenuItem())

        # 3. Actions
        open_home = Gtk.MenuItem(label="🏠 Abrir Google Drive (Início)")
        open_home.connect("activate", lambda _: self.on_open_home() if self.on_open_home else None)
        menu.append(open_home)

        open_folder = Gtk.MenuItem(label="📂 Abrir pasta de arquivos no Drive")
        open_folder.connect("activate", self._on_open_folder)
        menu.append(open_folder)

        open_web = Gtk.MenuItem(label="🌐 Abrir Google Drive na Web")
        open_web.connect("activate", lambda _: webbrowser.open("https://drive.google.com"))
        menu.append(open_web)

        menu.append(Gtk.SeparatorMenuItem())

        # 4. Pause / Resume
        self._last_paused_state = bool(self.sync_worker and self.sync_worker.paused)
        self.pause_item = Gtk.MenuItem(
            label="▶️ Retomar Sincronização" if self._last_paused_state else "⏸️ Pausar Sincronização"
        )
        self.pause_item.connect("activate", self._on_toggle_pause)
        menu.append(self.pause_item)

        # 5. Check Updates (Dual Channel)
        update_omaha = Gtk.MenuItem(label="🔄 Atualização Oficial do Google Drive (Google)")
        update_omaha.connect("activate", self._on_check_updates)
        menu.append(update_omaha)

        update_github = Gtk.MenuItem(label="⬆️ Atualização do Programa Linux (GitHub)")
        update_github.connect("activate", self._on_check_github_updates)
        menu.append(update_github)

        # 6. Preferences
        pref_item = Gtk.MenuItem(label="⚙️ Preferências...")
        if self.on_open_settings:
            pref_item.connect("activate", lambda _: self.on_open_settings())
        menu.append(pref_item)

        # 7. Diagnostic / Report Issue
        report_item = Gtk.MenuItem(label="🐛 Relatar Problema / Diagnóstico...")
        report_item.connect("activate", self._on_report_issue)
        menu.append(report_item)

        menu.append(Gtk.SeparatorMenuItem())

        # 8. Quit
        quit_item = Gtk.MenuItem(label="❌ Encerrar")
        quit_item.connect("activate", lambda _: self.on_quit() if self.on_quit else Gtk.main_quit())
        menu.append(quit_item)

        menu.show_all()
        self.indicator.set_menu(menu)
        self.menu = menu

    def _on_toggle_pause(self, _):
        if not self.sync_worker:
            return
        if self.sync_worker.paused:
            self.sync_worker.resume()
        else:
            self.sync_worker.pause()
        self._on_timer_tick()

    def _on_login_click(self, _):
        if self.on_open_settings:
            self.on_open_settings()

    def _on_open_folder(self, _):
        try:
            from core.config import get_account_mount_point, DEFAULT_MOUNT_POINT
            accs = self.db.get_accounts() if self.db else []
            if accs:
                acc = accs[0]
                mount_pt = get_account_mount_point(self.config, acc.get("account_id", ""), email=acc.get("email", ""))
            else:
                mount_pt = self.config.get("mount_point", DEFAULT_MOUNT_POINT)
            subprocess.Popen(["xdg-open", mount_pt], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print(f"[Tray] Erro ao abrir pasta do Drive: {e}")

    def _on_check_updates(self, _):
        if not self.updater:
            return

        def _worker():
            try:
                res = self.updater.check_update()
            except Exception as e:
                res = {"error": str(e)}

            def _show():
                if res and res.get("has_update"):
                    dialog = Gtk.MessageDialog(
                        message_type=Gtk.MessageType.INFO,
                        buttons=Gtk.ButtonsType.OK,
                        text=f"Nova versão oficial encontrada: {res['latest_version']}!"
                    )
                    size_mb = int(res.get("size_bytes") or 0) // (1024 * 1024)
                    dialog.format_secondary_text(f"Atualização disponível no CDN da Google.\nTamanho: {size_mb} MB.")
                    dialog.run()
                    dialog.destroy()
                else:
                    dialog = Gtk.MessageDialog(
                        message_type=Gtk.MessageType.INFO,
                        buttons=Gtk.ButtonsType.OK,
                        text="Você já está com a versão mais recente do Google Drive."
                    )
                    dialog.run()
                    dialog.destroy()
                return False

            GLib.idle_add(_show)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_check_github_updates(self, _):
        if not self.github_updater:
            return

        def _worker():
            try:
                res = self.github_updater.check_update()
            except Exception:
                res = None

            def _show():
                if res and res.get("has_update"):
                    dialog = Gtk.MessageDialog(
                        message_type=Gtk.MessageType.INFO,
                        buttons=Gtk.ButtonsType.OK,
                        text=f"Nova melhoria do cliente Linux disponível: {res['new_version']}!"
                    )
                    dialog.format_secondary_text(f"Atualização: {res.get('title')}\nAplicando atualização...")
                    dialog.run()
                    dialog.destroy()

                    def _apply():
                        try:
                            if self.github_updater.apply_update(res):
                                self.github_updater.notify_user_and_restart(res)
                        except Exception as e:
                            print(f"[GitHubUpdater] Erro ao aplicar atualização: {e}")

                    threading.Thread(target=_apply, daemon=True).start()
                else:
                    dialog = Gtk.MessageDialog(
                        message_type=Gtk.MessageType.INFO,
                        buttons=Gtk.ButtonsType.OK,
                        text="O programa Linux já está com as melhorias mais recentes do GitHub."
                    )
                    dialog.run()
                    dialog.destroy()
                return False

            GLib.idle_add(_show)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_report_issue(self, _):
        from core.diagnostic import CrashReporter
        report = CrashReporter.generate_report(custom_notes="Relatado via menu da bandeja")
        CrashReporter.report_issue(report)

    def run(self):
        if self._gui_active and HAS_GTK:
            Gtk.main()
        else:
            import time
            while True:
                time.sleep(5)
