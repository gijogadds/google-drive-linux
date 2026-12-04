"""
Google Drive for Linux - Google Drive API v3 Client
Handles incremental delta sync (changes.list), chunked range downloads (FUSE streaming),
8 MB chunked resumable uploads, offline Google Docs export, safe trash, and proxy support.
"""
import io
import os
import ssl
import json
import time
import random
import threading
import urllib.parse
import urllib.request
import urllib.error
from typing import Optional, Dict, Any, List, Callable

try:
    import urllib3
    HAS_URLLIB3 = True
except ImportError:
    urllib3 = None
    HAS_URLLIB3 = False

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
UPLOAD_API_BASE = "https://www.googleapis.com/upload/drive/v3"

# 8 MB chunk size for resumable uploads (must be a multiple of 256 KiB per Google Drive spec)
RESUMABLE_CHUNK_SIZE = 8 * 1024 * 1024


class AccountRateLimiter:
    """Thread-safe Token Bucket + shared 403/429 cooldown per Google account."""

    def __init__(self, rate_per_sec: float = 8.0, burst: float = 12.0):
        self.rate = max(1.0, float(rate_per_sec))
        self.capacity = max(1.0, float(burst))
        self.tokens = self.capacity
        self.last_refill = time.monotonic()
        self.cooldown_until = 0.0
        self._lock = threading.Lock()

    def acquire(self, interactive: bool = False):
        while True:
            wait_sec = 0.0
            with self._lock:
                now = time.monotonic()
                if now < self.cooldown_until:
                    rem = self.cooldown_until - now
                    # Never let background SyncWorker 30s cooldowns freeze interactive FUSE video streaming
                    if interactive and rem > 1.5:
                        return
                    wait_sec = rem
                else:
                    elapsed = now - self.last_refill
                    if elapsed > 0:
                        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                        self.last_refill = now
                    if self.tokens >= 1.0:
                        self.tokens -= 1.0
                        return
                    wait_sec = (1.0 - self.tokens) / self.rate
            if wait_sec > 0:
                time.sleep(min(wait_sec, 2.0))

    def notify_rate_limit(self, cooldown_sec: float = 4.0):
        with self._lock:
            target = time.monotonic() + max(0.5, min(float(cooldown_sec), 60.0))
            if target > self.cooldown_until:
                self.cooldown_until = target
            self.tokens = 0.0


class BandwidthThrottle:
    """Simple leaky-bucket bandwidth limiter (KB/s -> bytes/sec). 0 = unlimited."""

    def __init__(self, limit_kbps: float = 0.0):
        self.limit_bps = max(0.0, float(limit_kbps)) * 1024.0
        self._lock = threading.Lock()
        self._next_allowed = time.monotonic()

    def consume(self, num_bytes: int):
        if self.limit_bps <= 0 or num_bytes <= 0:
            return
        with self._lock:
            now = time.monotonic()
            if now > self._next_allowed:
                self._next_allowed = now
            self._next_allowed += num_bytes / self.limit_bps
            wait = self._next_allowed - now
        if wait > 0:
            time.sleep(min(wait, 5.0))


_ACCOUNT_RATE_LIMITERS: Dict[str, AccountRateLimiter] = {}
_RATE_LIMITERS_GUARD = threading.Lock()


def get_account_rate_limiter(account_id: str) -> AccountRateLimiter:
    with _RATE_LIMITERS_GUARD:
        limiter = _ACCOUNT_RATE_LIMITERS.get(account_id)
        if limiter is None:
            limiter = AccountRateLimiter(rate_per_sec=8.0, burst=12.0)
            _ACCOUNT_RATE_LIMITERS[account_id] = limiter
        return limiter


class _Urllib3ResponseAdapter:
    """Adapts a urllib3 streaming HTTPResponse to urllib.request response context-manager semantics."""

    def __init__(self, resp):
        self._resp = resp
        self.status = resp.status
        self.headers = resp.headers

    def read(self, amt: Optional[int] = None) -> bytes:
        if amt is None:
            return self._resp.read()
        return self._resp.read(amt, decode_content=True)

    def close(self):
        try:
            self._resp.release_conn()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


class DriveAPI:
    def __init__(
        self,
        auth_manager,
        account_id: str,
        proxy_config: Optional[Dict[str, Any]] = None,
        upload_limit_kbps: float = 0.0,
        download_limit_kbps: float = 0.0,
    ):
        self.auth_manager = auth_manager
        self.account_id = account_id
        self.proxy_config = proxy_config or {}
        self._opener = self._build_opener()
        self._http_pool = self._build_urllib3_pool()
        self._rate_limiter = get_account_rate_limiter(account_id)
        self._upload_throttle = BandwidthThrottle(upload_limit_kbps)
        self._download_throttle = BandwidthThrottle(download_limit_kbps)
        self.last_rate_limited_at: float = 0.0
        self.last_request_failed: bool = False

    def _build_urllib3_pool(self):
        """Build a persistent TLS Keep-Alive connection pool via urllib3 when available."""
        if not HAS_URLLIB3:
            return None
        try:
            ssl_ctx = ssl.create_default_context()
            ca_bundle = "/etc/ssl/certs/ca-certificates.crt"
            if os.path.exists(ca_bundle):
                try:
                    ssl_ctx.load_verify_locations(cafile=ca_bundle)
                except Exception:
                    pass
            mode = (self.proxy_config.get("mode") or "SYSTEM").upper()
            if mode == "MANUAL" and self.proxy_config.get("host") and self.proxy_config.get("port"):
                ptype = (self.proxy_config.get("type") or "HTTP").lower()
                host = self.proxy_config["host"]
                port = self.proxy_config["port"]
                user = self.proxy_config.get("username")
                pwd = self.proxy_config.get("password")
                auth_part = f"{urllib.parse.quote(user)}:{urllib.parse.quote(pwd or '')}@" if user else ""
                proxy_url = f"{ptype}://{auth_part}{host}:{port}"
                return urllib3.ProxyManager(proxy_url, num_pools=8, maxsize=16, retries=False, ssl_context=ssl_ctx)
            return urllib3.PoolManager(num_pools=8, maxsize=16, retries=False, ssl_context=ssl_ctx)
        except Exception:
            return None

    def set_bandwidth_limits(self, upload_limit_kbps: float = 0.0, download_limit_kbps: float = 0.0):
        self._upload_throttle = BandwidthThrottle(upload_limit_kbps)
        self._download_throttle = BandwidthThrottle(download_limit_kbps)

    def _build_opener(self) -> urllib.request.OpenerDirector:
        """Build URL opener with optional manual/system proxy support."""
        mode = (self.proxy_config.get("mode") or "SYSTEM").upper()
        if mode == "NONE":
            return urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if mode == "MANUAL" and self.proxy_config.get("host") and self.proxy_config.get("port"):
            ptype = (self.proxy_config.get("type") or "HTTP").lower()
            host = self.proxy_config["host"]
            port = self.proxy_config["port"]
            user = self.proxy_config.get("username")
            pwd = self.proxy_config.get("password")
            auth_part = f"{urllib.parse.quote(user)}:{urllib.parse.quote(pwd or '')}@" if user else ""
            proxy_url = f"{ptype}://{auth_part}{host}:{port}"
            return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        return urllib.request.build_opener()

    def _urlopen(self, req: urllib.request.Request, timeout: int = 20):
        self._rate_limiter.acquire(interactive=req.has_header("Range"))
        if self._http_pool is not None:
            method = req.get_method()
            headers = dict(req.header_items())
            body = req.data
            resp = self._http_pool.request(
                method,
                req.full_url,
                body=body,
                headers=headers,
                preload_content=False,
                timeout=timeout,
                retries=False,
            )
            if resp.status >= 400 or resp.status == 308:
                err_data = resp.read()
                resp.release_conn()
                raise urllib.error.HTTPError(
                    req.full_url,
                    resp.status,
                    resp.reason or f"HTTP {resp.status}",
                    resp.headers,
                    io.BytesIO(err_data),
                )
            return _Urllib3ResponseAdapter(resp)
        return self._opener.open(req, timeout=timeout)

    def _get_headers(self, extra_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        token = self.auth_manager.get_valid_token(self.account_id)
        if not token:
            token = self.auth_manager.refresh_access_token(self.account_id)
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": "GoogleDriveLinuxClient/133.0",
            "Connection": "keep-alive",
        }
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _sleep_backoff(self, attempt: int, retry_after: Optional[str] = None):
        if retry_after:
            try:
                delay = min(float(retry_after), 60.0)
                if delay > 0:
                    time.sleep(delay)
                    return
            except ValueError:
                pass
        # Exponential backoff with jitter (2s, 4s, 8s, 16s + random jitter)
        base = min(2.0 * (2 ** attempt), 32.0)
        time.sleep(base + random.uniform(0.1, 1.0))

    def _request_json(
        self,
        url: str,
        method: str = "GET",
        payload: Optional[Dict[str, Any]] = None,
        timeout: int = 15,
    ) -> Optional[Dict[str, Any]]:
        data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        extra_hdrs = {"Content-Type": "application/json; charset=UTF-8"} if payload is not None else None

        self.last_request_failed = False
        for attempt in range(4):
            req = urllib.request.Request(url, data=data_bytes, headers=self._get_headers(extra_hdrs), method=method)
            try:
                with self._urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass

                is_auth_error = (e.code == 401) or (
                    e.code == 403 and any(k in err_body for k in ("authError", "invalidCredentials", "tokenExpired", "Invalid Credentials"))
                )
                if is_auth_error and attempt == 0:
                    self.auth_manager.refresh_access_token(self.account_id)
                    continue

                is_retryable = (
                    e.code in (429, 500, 502, 503, 504)
                    or (e.code == 403 and ("rateLimit" in err_body or "userRateLimitExceeded" in err_body))
                )
                if is_retryable:
                    self.last_rate_limited_at = time.monotonic()
                if is_retryable and attempt < 3:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    try:
                        cd = float(retry_after) if retry_after else min(3.0 * (2 ** attempt), 24.0)
                    except ValueError:
                        cd = 4.0
                    self._rate_limiter.notify_rate_limit(cd)
                    self._sleep_backoff(attempt, retry_after=retry_after)
                    continue

                self.last_request_failed = True
                if "rateLimit" in err_body or e.code == 429:
                    self.last_rate_limited_at = time.monotonic()
                    self._rate_limiter.notify_rate_limit(30.0)
                    print(f"[API] Google Rate Limit atingido ({e.code}), aguardando janela de requisições...")
                else:
                    print(f"[API] HTTP {e.code} em {url.split('?')[0]}: {e}")
                return None
            except Exception as e:
                if attempt < 2:
                    self._sleep_backoff(attempt)
                    continue
                self.last_request_failed = True
                print(f"[API] Erro em {url.split('?')[0]}: {e}")
                return None
        self.last_request_failed = True
        return None

    # --- Account & Quota ---
    def get_about(self) -> Optional[Dict[str, Any]]:
        url = f"{DRIVE_API_BASE}/about?fields=storageQuota,user"
        return self._request_json(url, timeout=10)

    # --- Incremental Delta Sync (Changes API v3) ---
    def get_start_page_token(self) -> Optional[str]:
        """Obtain the initial startPageToken for incremental changes.list polling."""
        params = {"supportsAllDrives": "true"}
        url = f"{DRIVE_API_BASE}/changes/startPageToken?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, timeout=10)
        return res.get("startPageToken") if res else None

    # --- Shared File Field Selector ---
    FILE_FIELDS = (
        "id,name,mimeType,parents,size,md5Checksum,modifiedTime,createdTime,"
        "trashed,starred,shared,ownedByMe,driveId,webViewLink,thumbnailLink,"
        "sharingUser(displayName,emailAddress),"
        "owners(displayName,emailAddress),"
        "shortcutDetails(targetId,targetMimeType),"
        "capabilities(canEdit,canAddChildren,canTrash,canDelete,canRename,canRemoveMyDriveParent,canShare)"
    )

    def list_changes(self, page_token: str, page_size: int = 500) -> Dict[str, Any]:
        """Fetch incremental changes since page_token (reduces API usage by >95%)."""
        fields = (
            "nextPageToken,newStartPageToken,"
            f"changes(fileId,removed,time,driveId,file({self.FILE_FIELDS}))"
        )
        params = {
            "pageToken": page_token,
            "pageSize": page_size,
            "fields": fields,
            "includeRemoved": "true",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        url = f"{DRIVE_API_BASE}/changes?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, timeout=20)
        return res if res is not None else {"changes": []}

    # --- Listing & Search ---
    def list_files(
        self,
        q: str = "trashed = false",
        page_size: int = 100,
        page_token: Optional[str] = None,
        drive_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        fields = f"nextPageToken,files({self.FILE_FIELDS})"
        params: Dict[str, Any] = {
            "q": q,
            "pageSize": page_size,
            "fields": fields,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if drive_id:
            params["corpora"] = "drive"
            params["driveId"] = drive_id
        if page_token:
            params["pageToken"] = page_token

        url = f"{DRIVE_API_BASE}/files?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, timeout=15)
        return res if res is not None else {"files": []}

    def list_shared_with_me(self, page_size: int = 200, page_token: Optional[str] = None) -> Dict[str, Any]:
        """List files and folders explicitly shared with the user."""
        return self.list_files(q="sharedWithMe = true and trashed = false", page_size=page_size, page_token=page_token)

    def list_shared_drives(self, page_size: int = 100, page_token: Optional[str] = None) -> Dict[str, Any]:
        """List Team Drives / Shared Drives accessible by the account."""
        params: Dict[str, Any] = {
            "pageSize": page_size,
            "fields": "nextPageToken,drives(id,name,colorRgb,backgroundImageLink,createdTime,hidden,capabilities(canAddChildren,canRename,canEdit,canShare))",
        }
        if page_token:
            params["pageToken"] = page_token
        url = f"{DRIVE_API_BASE}/drives?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, timeout=15)
        return res if res is not None else {"drives": []}

    def list_shared_drive_files(
        self,
        drive_id: str,
        parent_id: Optional[str] = None,
        page_size: int = 200,
        page_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List items inside a specific Shared Drive (optionally filtered by parent folder)."""
        target_parent = parent_id or drive_id
        q = f"'{target_parent}' in parents and trashed = false"
        return self.list_files(q=q, page_size=page_size, page_token=page_token, drive_id=drive_id)

    def search_files_online(self, query: str, page_size: int = 60) -> List[Dict[str, Any]]:
        """Search files directly on Google Drive API v3 by name."""
        q_escaped = (query or "").strip().replace("\\", "\\\\").replace("'", "\\'")
        if not q_escaped:
            return []
        q_str = f"name contains '{q_escaped}' and trashed = false"
        res = self.list_files(q=q_str, page_size=page_size)
        return res.get("files", [])

    def get_file_metadata(self, file_id: str) -> Optional[Dict[str, Any]]:
        params = {"fields": self.FILE_FIELDS, "supportsAllDrives": "true"}
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?{urllib.parse.urlencode(params)}"
        return self._request_json(url, timeout=10)

    @staticmethod
    def _is_rate_limit_http_error(code: int, err_body: str) -> bool:
        if code in (429, 500, 502, 503, 504):
            return True
        if code == 403 and any(
            k in err_body for k in ("rateLimitExceeded", "userRateLimitExceeded", "rateLimit", "RATE_LIMIT_EXCEEDED")
        ):
            return True
        return False

    @staticmethod
    def _is_auth_http_error(code: int, err_body: str) -> bool:
        if code == 401:
            return True
        if code == 403 and any(
            k in err_body for k in ("authError", "invalidCredentials", "tokenExpired", "Invalid Credentials")
        ):
            return True
        return False

    # --- Downloads & Exports ---
    def read_range(self, file_id: str, offset: int, length: int) -> bytes:
        """Read a specific byte range of a file (Crucial for FUSE streaming) with 403 rateLimit retry."""
        end_offset = offset + length - 1
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?alt=media&supportsAllDrives=true"
        max_attempts = 6
        for attempt in range(max_attempts):
            headers = self._get_headers({"Range": f"bytes={offset}-{end_offset}"})
            req = urllib.request.Request(url, headers=headers)
            try:
                with self._urlopen(req, timeout=45) as resp:
                    data = resp.read()
                    self._download_throttle.consume(len(data))
                    return data
            except urllib.error.HTTPError as e:
                if e.code == 416:
                    return b""
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass
                if self._is_auth_http_error(e.code, err_body) and attempt == 0:
                    self.auth_manager.refresh_access_token(self.account_id)
                    continue
                if self._is_rate_limit_http_error(e.code, err_body) and attempt < max_attempts - 1:
                    self.last_rate_limited_at = time.monotonic()
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    if retry_after:
                        try:
                            self._rate_limiter.notify_rate_limit(float(retry_after))
                        except ValueError:
                            self._rate_limiter.notify_rate_limit(4.0)
                        self._sleep_backoff(attempt, retry_after=retry_after)
                    else:
                        # Responsive backoff for interactive FUSE streaming (0.6s, 1.5s, 3.0s, 6.0s + jitter)
                        delay = min(0.6 * (2 ** attempt), 8.0) + random.uniform(0.1, 0.5)
                        self._rate_limiter.notify_rate_limit(delay)
                        time.sleep(delay)
                    continue
                print(f"[API] HTTP Error read_range {file_id} [{offset}-{end_offset}]: {e}")
                return b""
            except Exception as e:
                if attempt < max_attempts - 1:
                    delay = min(0.6 * (2 ** attempt), 6.0) + random.uniform(0.1, 0.4)
                    time.sleep(delay)
                    continue
                print(f"[API] Error read_range {file_id}: {e}")
                return b""
        return b""

    def download_full_file(self, file_id: str, dest_path: str, progress_cb: Optional[Callable[[int, int], None]] = None) -> bool:
        """Download entire file to local cache atomically with bounded memory (64 KiB chunks) and 403 rateLimit retry."""
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?alt=media&supportsAllDrives=true"
        tmp_dest = f"{dest_path}.{threading.get_ident()}.tmp"
        max_attempts = 4
        for attempt in range(max_attempts):
            req = urllib.request.Request(url, headers=self._get_headers())
            try:
                os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
                downloaded = 0
                with self._urlopen(req, timeout=90) as resp, open(tmp_dest, "wb") as f_out:
                    total = int(resp.headers.get("Content-Length") or 0)
                    while True:
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        self._download_throttle.consume(len(chunk))
                        f_out.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb:
                            progress_cb(downloaded, total)
                os.replace(tmp_dest, dest_path)
                return True
            except urllib.error.HTTPError as e:
                if os.path.exists(tmp_dest):
                    try:
                        os.remove(tmp_dest)
                    except OSError:
                        pass
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass
                if self._is_auth_http_error(e.code, err_body) and attempt == 0:
                    self.auth_manager.refresh_access_token(self.account_id)
                    continue
                if self._is_rate_limit_http_error(e.code, err_body) and attempt < max_attempts - 1:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    self._sleep_backoff(attempt, retry_after=retry_after)
                    continue
                print(f"[API] Error downloading file {file_id}: {e}")
                return False
            except Exception as e:
                if os.path.exists(tmp_dest):
                    try:
                        os.remove(tmp_dest)
                    except OSError:
                        pass
                if attempt < max_attempts - 1:
                    self._sleep_backoff(attempt)
                    continue
                print(f"[API] Error downloading file {file_id}: {e}")
                return False
        return False

    def export_google_doc(self, file_id: str, export_mime: str, dest_path: str) -> bool:
        """Export a native Google Workspace document (Docs/Sheets/Slides) to an offline format (.odt/.docx/etc.)."""
        params = {"mimeType": export_mime}
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}/export?{urllib.parse.urlencode(params)}"
        tmp_dest = f"{dest_path}.{threading.get_ident()}.tmp"
        for attempt in range(4):
            req = urllib.request.Request(url, headers=self._get_headers())
            try:
                os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
                with self._urlopen(req, timeout=60) as resp, open(tmp_dest, "wb") as f_out:
                    while True:
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        f_out.write(chunk)
                os.replace(tmp_dest, dest_path)
                return True
            except urllib.error.HTTPError as e:
                if os.path.exists(tmp_dest):
                    try:
                        os.remove(tmp_dest)
                    except OSError:
                        pass
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass
                if self._is_auth_http_error(e.code, err_body) and attempt == 0:
                    self.auth_manager.refresh_access_token(self.account_id)
                    continue
                if self._is_rate_limit_http_error(e.code, err_body) and attempt < 3:
                    self._sleep_backoff(attempt)
                    continue
                print(f"[API] Error exporting Google Doc {file_id} as {export_mime}: {e}")
                return False
            except Exception as e:
                if os.path.exists(tmp_dest):
                    try:
                        os.remove(tmp_dest)
                    except OSError:
                        pass
                print(f"[API] Error exporting Google Doc {file_id}: {e}")
                return False
        return False

    # --- Chunked Resumable Uploads (8 MB chunks, constant RAM, crash-resumable) ---
    def probe_resumable_session(self, session_url: str, file_size: int) -> tuple:
        """
        Query an existing Google resumable upload session to recover offset after restart/disconnect.
        Returns (status, next_offset_or_result_dict):
          - ('resume', offset_int)
          - ('done', metadata_dict)
          - ('expired', 0)
        """
        req = urllib.request.Request(
            session_url,
            data=b"",
            headers={
                "Content-Length": "0",
                "Content-Range": f"bytes */{file_size}",
            },
            method="PUT",
        )
        try:
            with self._urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                return ("done", json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            if e.code == 308:
                rng = e.headers.get("Range") if e.headers else None
                if rng and "-" in rng:
                    try:
                        return ("resume", int(rng.split("-")[-1]) + 1)
                    except ValueError:
                        return ("resume", 0)
                return ("resume", 0)
            return ("expired", 0)
        except Exception:
            return ("expired", 0)

    def _upload_resumable_chunks(
        self,
        session_url: str,
        local_path: str,
        file_size: int,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        initial_offset: int = 0,
        session_cb: Optional[Callable[[str, int], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Stream local_path to a Google resumable upload session in 8 MB chunks."""
        if file_size == 0:
            put_req = urllib.request.Request(
                session_url,
                data=b"",
                headers={"Content-Length": "0", "Content-Type": "application/octet-stream"},
                method="PUT",
            )
            with self._urlopen(put_req, timeout=30) as put_resp:
                return json.loads(put_resp.read().decode("utf-8"))

        offset = max(0, int(initial_offset))
        with open(local_path, "rb") as f:
            while offset < file_size:
                f.seek(offset)
                chunk = f.read(RESUMABLE_CHUNK_SIZE)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                headers = {
                    "Content-Length": str(len(chunk)),
                    "Content-Type": "application/octet-stream",
                    "Content-Range": f"bytes {offset}-{end}/{file_size}",
                }

                chunk_ok = False
                for attempt in range(4):
                    self._upload_throttle.consume(len(chunk))
                    put_req = urllib.request.Request(session_url, data=chunk, headers=headers, method="PUT")
                    try:
                        with self._urlopen(put_req, timeout=90) as put_resp:
                            raw = put_resp.read().decode("utf-8")
                            if progress_cb:
                                progress_cb(end + 1, file_size)
                            if session_cb:
                                session_cb("", file_size)
                            return json.loads(raw) if raw.strip() else {}
                    except urllib.error.HTTPError as e:
                        if e.code == 308:
                            rng = e.headers.get("Range") if e.headers else None
                            if rng and "-" in rng:
                                try:
                                    offset = int(rng.split("-")[-1]) + 1
                                except ValueError:
                                    offset = end + 1
                            else:
                                offset = end + 1
                            if progress_cb:
                                progress_cb(offset, file_size)
                            if session_cb:
                                session_cb(session_url, offset)
                            chunk_ok = True
                            break
                        if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                            self._sleep_backoff(attempt)
                            continue
                        raise
                    except Exception:
                        if attempt < 3:
                            self._sleep_backoff(attempt)
                            continue
                        raise

                if not chunk_ok:
                    return None
        return None

    def upload_new_file(
        self,
        local_path: str,
        name: str,
        parent_id: Optional[str] = "root",
        mime_type: Optional[str] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        resume_session_url: Optional[str] = None,
        session_cb: Optional[Callable[[str, int], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Upload a newly created local file using chunked resumable upload protocol (supports restart recovery)."""
        file_size = os.path.getsize(local_path)

        if resume_session_url and file_size > 0:
            status, val = self.probe_resumable_session(resume_session_url, file_size)
            if status == "done":
                return val
            if status == "resume":
                return self._upload_resumable_chunks(
                    resume_session_url,
                    local_path,
                    file_size,
                    progress_cb=progress_cb,
                    initial_offset=val,
                    session_cb=session_cb,
                )

        metadata: Dict[str, Any] = {
            "name": name,
            "parents": [parent_id] if parent_id else ["root"],
        }
        if mime_type:
            metadata["mimeType"] = mime_type

        init_headers = self._get_headers({
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "application/octet-stream",
            "X-Upload-Content-Length": str(file_size),
        })
        init_url = f"{UPLOAD_API_BASE}/files?uploadType=resumable&supportsAllDrives=true&fields=id,name,mimeType,parents,size,md5Checksum,modifiedTime,createdTime"
        req = urllib.request.Request(init_url, data=json.dumps(metadata).encode("utf-8"), headers=init_headers, method="POST")

        try:
            with self._urlopen(req, timeout=20) as resp:
                session_url = resp.headers.get("Location")
            if not session_url:
                return None
            if session_cb:
                session_cb(session_url, 0)
            return self._upload_resumable_chunks(
                session_url, local_path, file_size, progress_cb=progress_cb, session_cb=session_cb
            )
        except Exception as e:
            print(f"[API] Error uploading file {name}: {e}")
            return None

    def update_file_content(
        self,
        file_id: str,
        local_path: str,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        resume_session_url: Optional[str] = None,
        session_cb: Optional[Callable[[str, int], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Update existing file content on Google Drive via chunked resumable upload (supports restart recovery)."""
        file_size = os.path.getsize(local_path)

        if resume_session_url and file_size > 0:
            status, val = self.probe_resumable_session(resume_session_url, file_size)
            if status == "done":
                return val
            if status == "resume":
                return self._upload_resumable_chunks(
                    resume_session_url,
                    local_path,
                    file_size,
                    progress_cb=progress_cb,
                    initial_offset=val,
                    session_cb=session_cb,
                )

        init_headers = self._get_headers({
            "X-Upload-Content-Type": "application/octet-stream",
            "X-Upload-Content-Length": str(file_size),
        })
        init_url = f"{UPLOAD_API_BASE}/files/{urllib.parse.quote(file_id)}?uploadType=resumable&supportsAllDrives=true&fields=id,name,mimeType,parents,size,md5Checksum,modifiedTime"
        req = urllib.request.Request(init_url, data=b"", headers=init_headers, method="PATCH")

        try:
            with self._urlopen(req, timeout=20) as resp:
                session_url = resp.headers.get("Location")
            if not session_url:
                return None
            if session_cb:
                session_cb(session_url, 0)
            return self._upload_resumable_chunks(
                session_url, local_path, file_size, progress_cb=progress_cb, session_cb=session_cb
            )
        except Exception as e:
            print(f"[API] Error updating content for {file_id}: {e}")
            return None

    # --- Folders, Safe Trash & Rename ---
    def create_folder(self, name: str, parent_id: Optional[str] = "root") -> Optional[Dict[str, Any]]:
        """Create a folder on Google Drive."""
        url = f"{DRIVE_API_BASE}/files?supportsAllDrives=true&fields=id,name,mimeType,parents,modifiedTime,createdTime"
        payload = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id] if parent_id else ["root"],
        }
        return self._request_json(url, method="POST", payload=payload, timeout=15)

    def remove_parent(self, file_id: str, parent_id: str) -> bool:
        """Remove a shared item from a My Drive parent folder (used when ownedByMe=false and canTrash=false)."""
        if not parent_id:
            return False
        params = {
            "removeParents": parent_id,
            "supportsAllDrives": "true",
        }
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, method="PATCH", payload={}, timeout=12)
        return res is not None

    def trash_file(self, file_id: str, parent_id: Optional[str] = None) -> bool:
        """Safely move a file or folder to Google Drive Trash (or remove from My Drive if shared and not owned)."""
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?supportsAllDrives=true"
        res = self._request_json(url, method="PATCH", payload={"trashed": True}, timeout=12)
        if res is not None:
            return True

        # Fallback for shared items (ownedByMe=false, canTrash=false, canRemoveMyDriveParent=true)
        meta = self.get_file_metadata(file_id)
        if not meta:
            return False
        if meta.get("trashed"):
            return True
        caps = meta.get("capabilities") or {}
        parents = meta.get("parents") or []
        if caps.get("canRemoveMyDriveParent") or (not meta.get("ownedByMe", True) and parents):
            target_parent = parents[0] if parents else (parent_id or "root")
            if self.remove_parent(file_id, target_parent):
                print(f"[API] Item compartilhado {file_id} removido de Meu Drive (removeParents={target_parent}).")
                return True
            if parent_id and parent_id != target_parent and self.remove_parent(file_id, parent_id):
                return True
        return False

    def delete_file(self, file_id: str, permanent: bool = False, parent_id: Optional[str] = None) -> bool:
        """Delete a file; defaults to safe Trash (or removeParents for shared items) unless permanent=True."""
        if not permanent:
            return self.trash_file(file_id, parent_id=parent_id)
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?supportsAllDrives=true"
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers=self._get_headers(), method="DELETE")
                with self._urlopen(req, timeout=10) as resp:
                    return resp.status in (200, 204)
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    self.auth_manager.refresh_access_token(self.account_id)
                    continue
                print(f"[API] Error permanently deleting {file_id}: {e}")
                return False
            except Exception as e:
                print(f"[API] Error permanently deleting {file_id}: {e}")
                return False
        return False

    def rename_file(self, file_id: str, new_name: str) -> bool:
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?supportsAllDrives=true"
        res = self._request_json(url, method="PATCH", payload={"name": new_name}, timeout=12)
        return res is not None

    def move_file(
        self,
        file_id: str,
        new_name: Optional[str] = None,
        add_parent: Optional[str] = None,
        remove_parent: Optional[str] = None,
    ) -> bool:
        """Rename and/or move a file or folder between parent directories on Google Drive."""
        params: Dict[str, str] = {"supportsAllDrives": "true"}
        if add_parent:
            params["addParents"] = add_parent
        if remove_parent:
            params["removeParents"] = remove_parent
        payload: Dict[str, Any] = {}
        if new_name:
            payload["name"] = new_name
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, method="PATCH", payload=payload, timeout=12)
        return res is not None

    # --- Sharing, Permissions & Shortcuts ---
    def list_permissions(self, file_id: str) -> List[Dict[str, Any]]:
        """List all sharing permissions for a file or folder."""
        params = {
            "supportsAllDrives": "true",
            "fields": "permissions(id,type,role,emailAddress,displayName,domain,allowFileDiscovery,expirationTime)",
        }
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}/permissions?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, timeout=12)
        return (res or {}).get("permissions", [])

    def create_permission(
        self,
        file_id: str,
        role: str = "reader",
        perm_type: str = "user",
        email_address: Optional[str] = None,
        domain: Optional[str] = None,
        send_notification: bool = True,
        email_message: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Share a file or folder with a user, group, domain, or anyone with link."""
        params: Dict[str, str] = {
            "supportsAllDrives": "true",
            "fields": "id,type,role,emailAddress,displayName,domain",
        }
        if perm_type in ("user", "group"):
            params["sendNotificationEmail"] = "true" if send_notification else "false"
            if email_message and send_notification:
                params["emailMessage"] = email_message

        payload: Dict[str, Any] = {
            "type": perm_type,
            "role": role,
        }
        if email_address and perm_type in ("user", "group"):
            payload["emailAddress"] = email_address.strip()
        if domain and perm_type == "domain":
            payload["domain"] = domain.strip()

        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}/permissions?{urllib.parse.urlencode(params)}"
        return self._request_json(url, method="POST", payload=payload, timeout=15)

    def update_permission(self, file_id: str, permission_id: str, role: str) -> Optional[Dict[str, Any]]:
        """Change the role (reader, commenter, writer) of an existing permission."""
        params = {
            "supportsAllDrives": "true",
            "fields": "id,type,role,emailAddress,displayName,domain",
        }
        url = (
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}"
            f"/permissions/{urllib.parse.quote(permission_id)}?{urllib.parse.urlencode(params)}"
        )
        return self._request_json(url, method="PATCH", payload={"role": role}, timeout=12)

    def delete_permission(self, file_id: str, permission_id: str) -> bool:
        """Revoke a sharing permission from a file or folder."""
        url = (
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}"
            f"/permissions/{urllib.parse.quote(permission_id)}?supportsAllDrives=true"
        )
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers=self._get_headers(), method="DELETE")
                with self._urlopen(req, timeout=12) as resp:
                    return resp.status in (200, 204)
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    self.auth_manager.refresh_access_token(self.account_id)
                    continue
                print(f"[API] Erro ao revogar permissão {permission_id} em {file_id}: {e}")
                return False
            except Exception as e:
                print(f"[API] Erro ao revogar permissão {permission_id} em {file_id}: {e}")
                return False
        return False

    def create_shortcut(
        self,
        target_id: str,
        name: Optional[str] = None,
        parent_id: str = "root",
    ) -> Optional[Dict[str, Any]]:
        """Create a Google Drive shortcut (e.g. 'Add shortcut to My Drive' for a shared folder/file)."""
        payload: Dict[str, Any] = {
            "mimeType": "application/vnd.google-apps.shortcut",
            "shortcutDetails": {"targetId": target_id},
            "parents": [parent_id] if parent_id else ["root"],
        }
        if name:
            payload["name"] = name
        params = {"supportsAllDrives": "true", "fields": self.FILE_FIELDS}
        url = f"{DRIVE_API_BASE}/files?{urllib.parse.urlencode(params)}"
        return self._request_json(url, method="POST", payload=payload, timeout=15)

    def get_web_link(self, file_id: str, is_directory: bool = False) -> str:
        """Return the canonical Google Drive web URL for a file or folder."""
        meta = self.get_file_metadata(file_id)
        if meta and meta.get("webViewLink"):
            return meta["webViewLink"]
        if is_directory:
            return f"https://drive.google.com/drive/folders/{file_id}?usp=sharing"
        return f"https://drive.google.com/file/d/{file_id}/view?usp=sharing"

    # --- Trash Restore, Starred & File Revisions ---
    def restore_file(self, file_id: str) -> bool:
        """Restore a file or folder from Google Drive Trash."""
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?supportsAllDrives=true"
        res = self._request_json(url, method="PATCH", payload={"trashed": False}, timeout=12)
        return res is not None

    def set_starred(self, file_id: str, starred: bool = True) -> bool:
        """Star or unstar a file or folder on Google Drive."""
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?supportsAllDrives=true"
        res = self._request_json(url, method="PATCH", payload={"starred": bool(starred)}, timeout=12)
        return res is not None

    def list_revisions(self, file_id: str, page_size: int = 50) -> List[Dict[str, Any]]:
        """List historical revisions (versions) of a file on Google Drive."""
        params = {
            "pageSize": page_size,
            "fields": "revisions(id,mimeType,modifiedTime,keepForever,size,originalFilename,lastModifyingUser(displayName,emailAddress))",
        }
        url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}/revisions?{urllib.parse.urlencode(params)}"
        res = self._request_json(url, timeout=15)
        return (res or {}).get("revisions", [])

    def download_revision(self, file_id: str, revision_id: str, dest_path: str) -> bool:
        """Download a specific historical revision of a file to dest_path."""
        url = (
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}"
            f"/revisions/{urllib.parse.quote(revision_id)}?alt=media"
        )
        tmp_dest = f"{dest_path}.{threading.get_ident()}.tmp"
        try:
            req = urllib.request.Request(url, headers=self._get_headers())
            os.makedirs(os.path.dirname(os.path.abspath(dest_path)) or ".", exist_ok=True)
            with self._urlopen(req, timeout=60) as resp, open(tmp_dest, "wb") as f_out:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self._download_throttle.consume(len(chunk))
                    f_out.write(chunk)
            os.replace(tmp_dest, dest_path)
            return True
        except Exception as e:
            if os.path.exists(tmp_dest):
                try:
                    os.remove(tmp_dest)
                except OSError:
                    pass
            print(f"[API] Erro ao baixar revisão {revision_id} de {file_id}: {e}")
            return False
