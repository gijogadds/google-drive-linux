"""
Google Drive for Linux - Google Omaha Auto-Updater
Queries official Google Update (Omaha v2/v3) servers to track, verify and apply Google Drive releases.
"""
import urllib.request
import json
import os
import io
import zipfile
import hashlib
import threading
import time
from typing import Optional, Dict, Any, Callable

OMAHA_ENDPOINT = "https://update.googleapis.com/service/update2/json"
GOOGLE_DRIVE_APP_ID = "{6BBAE539-2232-434A-A4E5-9A33560C6283}"


class OmahaUpdater(threading.Thread):
    def __init__(self, current_version: str = "132.0.0.0", check_interval_hours: int = 12, on_update_found: Optional[Callable] = None):
        super().__init__(daemon=True, name="OmahaUpdaterThread")
        self.current_version = current_version
        self.interval_sec = check_interval_hours * 3600
        self.on_update_found = on_update_found
        self.running = True
        self.last_check_result: Optional[Dict[str, Any]] = None
        self._last_notified_version: Optional[str] = None

    def run(self):
        print(f"[OmahaUpdater] Monitor de atualizações iniciado (versão atual: {self.current_version})")
        while self.running:
            try:
                result = self.check_update()
                self.last_check_result = result
                if result and result.get("has_update"):
                    latest = result.get("latest_version")
                    if latest and latest != self._last_notified_version:
                        self._last_notified_version = latest
                        print(f"[OmahaUpdater] Nova versão detectada pela Google: {latest}!")
                        if self.on_update_found:
                            self.on_update_found(result)
            except Exception as e:
                print(f"[OmahaUpdater] Falha na verificação de atualização: {e}")

            # Sleep in small slices to allow quick thread termination
            for _ in range(int(self.interval_sec // 10)):
                if not self.running:
                    break
                time.sleep(10)

    def stop(self):
        self.running = False

    def check_update(self) -> Optional[Dict[str, Any]]:
        """Query Google's production update servers for Google Drive."""
        payload = {
            "request": {
                "@os": "win",
                "@updater": "Omaha",
                "acceptformat": "crx3,file",
                "os": {
                    "platform": "win",
                    "version": "10.0.22631",
                    "arch": "x64"
                },
                "app": [
                    {
                        "appid": GOOGLE_DRIVE_APP_ID,
                        "version": self.current_version,
                        "updatecheck": {}
                    }
                ]
            }
        }

        req = urllib.request.Request(
            OMAHA_ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )

        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_text = resp.read().decode("utf-8")
                if raw_text.startswith(")]}'\n"):
                    raw_text = raw_text[5:]

                data = json.loads(raw_text)
                root = data.get("response") or data.get("gupdate") or {}
                apps = root.get("app") or []
                app_resp = apps[0] if isinstance(apps, list) and apps else {}
                update_info = app_resp.get("updatecheck") or {}

                if update_info.get("status") == "ok":
                    import re
                    manifest = update_info.get("manifest") or {}
                    pkgs = ((manifest.get("packages") or {}).get("package")) or []
                    pkg0 = pkgs[0] if isinstance(pkgs, list) and pkgs else {}
                    urls = ((update_info.get("urls") or {}).get("url")) or []
                    url0 = urls[0] if isinstance(urls, list) and urls else {}

                    codebase = update_info.get("codebase") or url0.get("codebase") or ""
                    pkg_name = pkg0.get("name") or ""
                    if codebase and pkg_name and codebase.endswith("/"):
                        codebase = codebase + pkg_name

                    version = manifest.get("version") or self.current_version
                    if version == self.current_version and codebase:
                        m = re.search(r"_(\d+\.\d+\.\d+\.\d+)", codebase)
                        if m:
                            version = m.group(1)

                    sha256 = update_info.get("hash_sha256") or pkg0.get("hash_sha256")
                    size_val = update_info.get("size") or pkg0.get("size") or 0
                    try:
                        size_int = int(size_val)
                    except (TypeError, ValueError):
                        size_int = 0

                    return {
                        "has_update": True,
                        "latest_version": version,
                        "download_url": codebase,
                        "sha256": sha256,
                        "size_bytes": size_int,
                    }
                else:
                    return {"has_update": False, "latest_version": self.current_version}
        except Exception as e:
            print(f"[OmahaUpdater] Erro ao consultar endpoint Omaha: {e}")
            return None

    def download_and_extract_assets(self, download_url: str, expected_sha256: str, target_assets_dir: str) -> bool:
        """Download update package from Google CDN, verify SHA-256, and extract HTML/UI assets."""
        if not expected_sha256:
            print("[OmahaUpdater] SHA-256 esperado ausente; abortando extração.")
            return False
        print(f"[OmahaUpdater] Baixando atualização do Google CDN: {download_url}")
        try:
            import struct
            req = urllib.request.Request(download_url, headers={"User-Agent": "GoogleUpdate/1.3.36.372"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload_bytes = resp.read()

            # Verify integrity
            h = hashlib.sha256(payload_bytes).hexdigest()
            if h.lower() != expected_sha256.lower():
                print(f"[OmahaUpdater] Falha no hash SHA-256. Esperado: {expected_sha256}, Obtido: {h}")
                return False

            # Parse CRX3 header ('Cr24' + uint32 version=3 + uint32 header_size)
            zip_offset = -1
            if len(payload_bytes) >= 12 and payload_bytes[:4] == b"Cr24":
                _magic, ver, hdr_size = struct.unpack_from("<4sII", payload_bytes, 0)
                if ver == 3 and 12 + hdr_size < len(payload_bytes):
                    zip_offset = 12 + hdr_size
            if zip_offset == -1:
                zip_offset = payload_bytes.find(b"PK\x03\x04")
            if zip_offset == -1:
                print("[OmahaUpdater] Arquivo ZIP não encontrado no pacote recebido")
                return False

            target_real = os.path.realpath(target_assets_dir)
            os.makedirs(target_real, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(payload_bytes[zip_offset:])) as zf:
                for file_info in zf.infolist():
                    if file_info.is_dir():
                        continue
                    # Extract only web dialogs and icons (with Zip Slip protection)
                    if file_info.filename.startswith("html/") or file_info.filename.endswith((".ico", ".svg", ".png", ".html", ".css")):
                        dest_path = os.path.realpath(os.path.join(target_real, file_info.filename))
                        if not (dest_path == target_real or dest_path.startswith(target_real + os.sep)):
                            continue
                        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                        with zf.open(file_info) as src, open(dest_path, "wb") as dst:
                            dst.write(src.read())

            print(f"[OmahaUpdater] Recursos da nova versão extraídos com sucesso em: {target_assets_dir}")
            return True
        except Exception as e:
            print(f"[OmahaUpdater] Erro ao processar download da atualização: {e}")
            return False
