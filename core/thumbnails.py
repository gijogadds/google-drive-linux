"""
Google Drive for Linux - Freedesktop Thumbnail Hydrator
Populates ~/.cache/thumbnails/{large,x-large} using Google Drive's server-side thumbnailLink
so Nautilus displays instant thumbnails for videos, PDFs, images, and Docs without downloading
multi-hundred-megabyte files or triggering Drive API download quotas.
"""
import hashlib
import io
import os
import re
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

THUMB_CACHE_ROOT = os.path.expanduser("~/.cache/thumbnails")
THUMB_LARGE_DIR = os.path.join(THUMB_CACHE_ROOT, "large")
THUMB_XLARGE_DIR = os.path.join(THUMB_CACHE_ROOT, "x-large")
THUMB_FAIL_DIR = os.path.join(THUMB_CACHE_ROOT, "fail", "gnome-thumbnail-factory")

THUMBNAILABLE_PREFIXES = ("image/", "video/")
THUMBNAILABLE_MIMES = {
    "application/pdf",
    "application/vnd.google-apps.document",
    "application/vnd.google-apps.spreadsheet",
    "application/vnd.google-apps.presentation",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def path_to_file_uri(abs_path: str) -> str:
    """Convert an absolute POSIX path to a canonical RFC 3986 file:// URI matching GIO/Nautilus."""
    return "file://" + urllib.parse.quote(abs_path, safe="/")


def uri_to_thumb_hash(uri: str) -> str:
    return hashlib.md5(uri.encode("utf-8")).hexdigest()


def is_thumbnailable_mime(mime_type: str) -> bool:
    if not mime_type:
        return False
    if mime_type.startswith(THUMBNAILABLE_PREFIXES):
        return True
    return mime_type in THUMBNAILABLE_MIMES


def _read_png_thumb_mtime(png_path: str) -> Optional[str]:
    """Quickly read Thumb::MTime tEXt chunk from an existing PNG thumbnail."""
    try:
        with open(png_path, "rb") as f:
            data = f.read(4096)
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        idx = 8
        while idx + 12 <= len(data):
            length = int.from_bytes(data[idx:idx + 4], "big")
            ctype = data[idx + 4:idx + 8]
            end = idx + 8 + length
            if end > len(data):
                break
            if ctype == b"tEXt":
                chunk = data[idx + 8:end]
                if chunk.startswith(b"Thumb::MTime\x00"):
                    return chunk.split(b"\x00", 1)[1].decode("latin1", errors="ignore")
            elif ctype == b"IDAT":
                break
            idx = end + 4
    except Exception:
        pass
    return None


def _read_png_thumb_uri(png_path: str) -> Optional[str]:
    """Quickly read Thumb::URI tEXt chunk from a PNG thumbnail."""
    try:
        with open(png_path, "rb") as f:
            data = f.read(4096)
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        idx = 8
        while idx + 12 <= len(data):
            length = int.from_bytes(data[idx:idx + 4], "big")
            ctype = data[idx + 4:idx + 8]
            end = idx + 8 + length
            if end > len(data):
                break
            if ctype == b"tEXt":
                chunk = data[idx + 8:end]
                if chunk.startswith(b"Thumb::URI\x00"):
                    return chunk.split(b"\x00", 1)[1].decode("latin1", errors="ignore")
            elif ctype == b"IDAT":
                break
            idx = end + 4
    except Exception:
        pass
    return None


def purge_failed_thumbnails_for_mount(mount_point: str) -> int:
    """Remove stale GNOME failed-thumbnail markers for files inside mount_point."""
    if not mount_point or not os.path.isdir(THUMB_FAIL_DIR):
        return 0
    prefix = path_to_file_uri(mount_point.rstrip("/")) + "/"
    removed = 0
    try:
        for fname in os.listdir(THUMB_FAIL_DIR):
            if not fname.endswith(".png"):
                continue
            fpath = os.path.join(THUMB_FAIL_DIR, fname)
            uri = _read_png_thumb_uri(fpath)
            if uri and uri.startswith(prefix):
                try:
                    os.remove(fpath)
                    removed += 1
                except OSError:
                    pass
    except Exception:
        pass
    return removed


def _upgrade_thumb_url(url: str, size: int = 512) -> str:
    """Request higher-resolution thumbnail from lh3.googleusercontent.com when possible."""
    if not url:
        return url
    return re.sub(r"=s\d+$", f"=s{size}", url)


def _write_freedesktop_png(raw_image_bytes: bytes, dest_path: str, uri: str, mtime: int, max_dim: int) -> bool:
    """Convert raw thumbnail bytes to a Freedesktop-compliant PNG with Thumb::URI and Thumb::MTime."""
    try:
        from PIL import Image, PngImagePlugin
    except ImportError:
        return False

    try:
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        with Image.open(io.BytesIO(raw_image_bytes)) as img:
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA")
            img.thumbnail((max_dim, max_dim))
            meta = PngImagePlugin.PngInfo()
            meta.add_text("Thumb::URI", uri)
            meta.add_text("Thumb::MTime", str(int(mtime)))
            meta.add_text("Software", "GNOME::ThumbnailFactory")

            tmp_path = f"{dest_path}.{threading.get_ident()}.tmp"
            try:
                img.save(tmp_path, format="PNG", pnginfo=meta)
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                os.replace(tmp_path, dest_path)
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                raise
        return True
    except Exception:
        return False


class ThumbnailHydrator:
    """Background worker pool that hydrates Nautilus thumbnails from Google Drive thumbnailLink."""

    def __init__(self, db, api, account_id: str, mount_point: str, max_workers: int = 3):
        self.db = db
        self.api = api
        self.account_id = account_id
        self.mount_point = mount_point.rstrip("/")
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ThumbHydrator")
        self._lock = threading.Lock()
        self._in_flight = set()
        self._refreshed_dirs = set()

    def hydrate_directory(self, dir_id: str, rel_dir_path: str, children: List[Dict[str, Any]], display_names: Dict[str, str]):
        """Schedule background thumbnail hydration for thumbnailable children in a directory."""
        if not self.mount_point or not children:
            return

        missing_links = []
        ready_items = []
        for child in children:
            if child.get("is_directory"):
                continue
            mime = child.get("mime_type", "")
            if not is_thumbnailable_mime(mime):
                continue
            cid = child["id"]
            if str(cid).startswith("local_"):
                continue
            disp_name = display_names.get(cid) or child["name"]
            rel_path = f"{rel_dir_path.rstrip('/')}/{disp_name}" if rel_dir_path not in ("", "/") else f"/{disp_name}"
            abs_path = self.mount_point + rel_path
            mtime = int(child.get("modified_time") or 0)
            tlink = child.get("thumbnail_link") or ""

            if tlink:
                ready_items.append((cid, abs_path, mtime, tlink))
            else:
                missing_links.append((cid, abs_path, mtime))

        for cid, abs_path, mtime, tlink in ready_items:
            self._schedule_item(cid, abs_path, mtime, tlink)

        # If items were indexed before thumbnail_link was stored, fetch them once per directory in background
        if missing_links and dir_id and not str(dir_id).startswith("__") and hasattr(self.api, "list_files"):
            with self._lock:
                if dir_id in self._refreshed_dirs:
                    return
                self._refreshed_dirs.add(dir_id)
            try:
                self._pool.submit(self._backfill_dir_thumbnails, dir_id, missing_links)
            except Exception:
                with self._lock:
                    self._refreshed_dirs.discard(dir_id)

    def _backfill_dir_thumbnails(self, dir_id: str, missing_links: List[tuple]):
        try:
            q = f"'{dir_id}' in parents and trashed = false"
            resp = self.api.list_files(q=q, page_size=200)
            if getattr(self.api, "last_request_failed", False):
                with self._lock:
                    self._refreshed_dirs.discard(dir_id)
                return
            files = resp.get("files", [])
            if not files:
                return
            link_map = {f["id"]: f.get("thumbnailLink", "") for f in files if f.get("thumbnailLink")}
            if not link_map:
                return
            # Persist thumbnail_link to SQLite
            try:
                with self.db._get_connection() as conn:
                    conn.executemany(
                        "UPDATE items SET thumbnail_link = ? WHERE id = ?",
                        [(lnk, fid) for fid, lnk in link_map.items()],
                    )
                    conn.commit()
            except Exception:
                pass
            for cid, abs_path, mtime in missing_links:
                tlink = link_map.get(cid)
                if tlink:
                    self._schedule_item(cid, abs_path, mtime, tlink)
        except Exception:
            with self._lock:
                self._refreshed_dirs.discard(dir_id)

    def _schedule_item(self, item_id: str, abs_path: str, mtime: int, thumb_url: str):
        uri = path_to_file_uri(abs_path)
        h = uri_to_thumb_hash(uri)
        xl_path = os.path.join(THUMB_XLARGE_DIR, f"{h}.png")

        # Skip if already up to date on disk
        if os.path.exists(xl_path) and _read_png_thumb_mtime(xl_path) == str(int(mtime)):
            return

        with self._lock:
            if h in self._in_flight:
                return
            self._in_flight.add(h)

        try:
            self._pool.submit(self._fetch_and_save, h, uri, mtime, thumb_url)
        except Exception:
            with self._lock:
                self._in_flight.discard(h)

    def _fetch_and_save(self, thumb_hash: str, uri: str, mtime: int, thumb_url: str):
        try:
            url = _upgrade_thumb_url(thumb_url, size=512)
            raw = self._download_thumb(url)
            if not raw and url != thumb_url:
                raw = self._download_thumb(thumb_url)
            if not raw:
                return

            xl_path = os.path.join(THUMB_XLARGE_DIR, f"{thumb_hash}.png")
            lg_path = os.path.join(THUMB_LARGE_DIR, f"{thumb_hash}.png")
            ok_xl = _write_freedesktop_png(raw, xl_path, uri, mtime, max_dim=512)
            _write_freedesktop_png(raw, lg_path, uri, mtime, max_dim=256)

            if ok_xl:
                fail_path = os.path.join(THUMB_FAIL_DIR, f"{thumb_hash}.png")
                if os.path.exists(fail_path):
                    try:
                        os.remove(fail_path)
                    except OSError:
                        pass
        finally:
            with self._lock:
                self._in_flight.discard(thumb_hash)

    @staticmethod
    def _is_trusted_google_thumb_url(url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url)
            host = (parsed.hostname or "").lower()
            return parsed.scheme == "https" and (
                host == "googleusercontent.com"
                or host.endswith(".googleusercontent.com")
                or host == "google.com"
                or host.endswith(".google.com")
                or host.endswith(".googleapis.com")
            )
        except Exception:
            return False

    def _download_thumb(self, url: str) -> Optional[bytes]:
        if not self._is_trusted_google_thumb_url(url):
            return None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GoogleDriveLinuxClient/133.0"})
            opener = self.api._urlopen if hasattr(self.api, "_urlopen") else urllib.request.urlopen
            with opener(req, timeout=12) as resp:
                data = resp.read(2 * 1024 * 1024)
                return data if data else None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and hasattr(self.api, "_get_headers"):
                try:
                    req = urllib.request.Request(url, headers=self.api._get_headers())
                    opener = self.api._urlopen if hasattr(self.api, "_urlopen") else urllib.request.urlopen
                    with opener(req, timeout=12) as resp:
                        data = resp.read(2 * 1024 * 1024)
                        return data if data else None
                except Exception:
                    return None
            return None
        except Exception:
            return None
