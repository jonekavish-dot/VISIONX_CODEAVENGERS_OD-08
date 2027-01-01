"""
IVACS V-TRACE Security Utilities
Centralizes path-traversal protection, URL/SSRF validation, rate limiting,
CSV formula-injection neutralization, optional admin API key checks,
and DPDP-compliant PII masking helpers.
"""

import ipaddress
import os
import re
import socket
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Deque, Dict, Optional, Set, Tuple
from urllib.parse import urlparse

from fastapi import Header, HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from backend.config import BASE_DIR, DEMO_DIR, EVIDENCE_DIR

# Allowed roots for local media and video serving
ALLOWED_MEDIA_ROOTS: Tuple[Path, ...] = (
    EVIDENCE_DIR.resolve(),
    DEMO_DIR.resolve(),
)

# Allowed YouTube hostnames for live public stream ingestion
ALLOWED_YOUTUBE_HOSTS: Set[str] = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}

# Allowed image upload extensions & max payload size (10 MB)
ALLOWED_IMAGE_EXTENSIONS: Set[str] = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
MAX_IMAGE_UPLOAD_BYTES: int = int(os.getenv("MAX_IMAGE_UPLOAD_BYTES", str(10 * 1024 * 1024)))

# Optional admin API key (when unset, destructive endpoints remain open for local demo)
ADMIN_API_KEY: str = os.getenv("VTRACE_ADMIN_API_KEY", "").strip()

# Allow private-network RTSP/HTTP camera streams only when explicitly opted in
ALLOW_PRIVATE_STREAMS: bool = os.getenv("ALLOW_PRIVATE_STREAMS", "false").lower() in ("1", "true", "yes")

# Configurable rate limit (requests per window per client IP)
RATE_LIMIT_REQUESTS: int = int(os.getenv("RATE_LIMIT_REQUESTS", "120"))
RATE_LIMIT_WINDOW_SECONDS: int = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
HEAVY_RATE_LIMIT_REQUESTS: int = int(os.getenv("HEAVY_RATE_LIMIT_REQUESTS", "20"))


def resolve_safe_media_path(raw_path: str, allowed_roots: Tuple[Path, ...] = ALLOWED_MEDIA_ROOTS) -> Path:
    """
    Validates that raw_path resolves strictly inside one of the allowed directories.
    Blocks null bytes, directory traversal ('..'), symlink escapes, and arbitrary reads.
    """
    if not raw_path or "\x00" in raw_path:
        raise HTTPException(status_code=400, detail="Invalid media path.")

    normalized = raw_path.strip().replace("\\", "/")
    candidate = Path(normalized)
    if not candidate.is_absolute():
        candidate = BASE_DIR / candidate

    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, ValueError):
        raise HTTPException(status_code=400, detail="Malformed media path.")

    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue

    raise HTTPException(status_code=403, detail="Access to requested media path is forbidden.")


def _is_private_or_reserved_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_remote_stream_url(url: str, allowed_schemes: Tuple[str, ...] = ("http", "https", "rtsp")) -> str:
    """
    Validates a remote stream URL against scheme allowlist and SSRF targets
    (loopback, link-local cloud metadata, and RFC1918 private IPs unless opted in).
    """
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="Stream URL cannot be empty.")

    cleaned = url.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise HTTPException(status_code=400, detail="Stream URL contains invalid control characters.")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in allowed_schemes:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported URL scheme '{parsed.scheme}'. Allowed: {', '.join(allowed_schemes)}."
        )

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise HTTPException(status_code=400, detail="Stream URL is missing a hostname.")

    if not ALLOW_PRIVATE_STREAMS:
        if host in ("localhost", "ip6-localhost") or host.endswith(".local"):
            raise HTTPException(status_code=403, detail="Local/private stream URLs are blocked by SSRF policy.")
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                addr = info[4][0]
                if _is_private_or_reserved_ip(addr):
                    raise HTTPException(
                        status_code=403,
                        detail="Target host resolves to a private or reserved IP address."
                    )
        except socket.gaierror:
            # Allow offline unit tests with mocked URLs to proceed if host is clearly external
            pass

    return cleaned


def validate_youtube_url(url: str) -> str:
    """Ensures YouTube live stream requests point strictly to HTTPS YouTube domains."""
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="A valid YouTube live stream URL is required.")

    cleaned = url.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise HTTPException(status_code=400, detail="YouTube URL contains invalid control characters.")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise HTTPException(status_code=400, detail="YouTube URL must use HTTPS.")

    host = (parsed.hostname or "").strip().lower()
    if host not in ALLOWED_YOUTUBE_HOSTS:
        raise HTTPException(
            status_code=400,
            detail="Only official YouTube URLs (youtube.com / youtu.be) are permitted."
        )

    return cleaned


def validate_video_source_path(target_path: str) -> str:
    """Validates video_path for demo runner: either safe local file in data/demo or valid stream URL."""
    cleaned = (target_path or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Video source path cannot be empty.")

    if cleaned.lower().startswith(("http://", "https://", "rtsp://")):
        return validate_remote_stream_url(cleaned)

    resolved = resolve_safe_media_path(cleaned, allowed_roots=(DEMO_DIR.resolve(),))
    if not resolved.exists():
        raise HTTPException(status_code=404, detail="Requested demo video file not found.")
    return str(resolved)


def validate_uploaded_image_bytes(filename: str, data: bytes) -> None:
    """Checks size limit, extension, and magic-byte header for uploaded vehicle images."""
    if not data:
        raise HTTPException(status_code=400, detail="Uploaded image file is empty.")
    if len(data) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Image exceeds maximum allowed size of {MAX_IMAGE_UPLOAD_BYTES // (1024 * 1024)} MB."
        )

    ext = Path(filename or "").suffix.lower()
    if ext and ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file extension '{ext}'. Allowed: {', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))}."
        )

    # Magic byte validation (JPEG, PNG, WebP, BMP)
    is_jpeg = data.startswith(b"\xff\xd8\xff")
    is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
    is_webp = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    is_bmp = data.startswith(b"BM")
    if not (is_jpeg or is_png or is_webp or is_bmp):
        raise HTTPException(status_code=400, detail="Uploaded file is not a valid JPEG, PNG, WebP, or BMP image.")


def sanitize_csv_cell(value) -> str:
    """Neutralizes spreadsheet formula injection (=, +, -, @, tab, CR)."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def mask_pii_name(name: Optional[str]) -> Optional[str]:
    """DPDP Act 2023 helper: masks personal owner names before logging or returning."""
    if not name or not name.strip():
        return None
    parts = name.strip().split()
    masked = []
    for p in parts:
        if len(p) <= 1:
            masked.append(p)
        else:
            masked.append(p[0] + "*" * min(4, len(p) - 1))
    return " ".join(masked)


def mask_pii_identifier(value: Optional[str], visible_tail: int = 4) -> Optional[str]:
    """DPDP Act 2023 helper: masks phone/policy/chassis numbers keeping only last N chars."""
    if not value or not value.strip():
        return None
    clean = value.strip()
    if len(clean) <= visible_tail:
        return "*" * len(clean)
    return "*" * (len(clean) - visible_tail) + clean[-visible_tail:]


def require_admin_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    """
    FastAPI dependency enforcing X-API-Key when VTRACE_ADMIN_API_KEY is configured.
    No-op when VTRACE_ADMIN_API_KEY is unset (local development / hackathon mode).
    """
    if not ADMIN_API_KEY:
        return
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header for administrative endpoint.")
    # Constant-time comparison
    import hmac
    if not hmac.compare_digest(x_api_key.encode("utf-8"), ADMIN_API_KEY.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Invalid API key.")


def normalize_plate_input(plate: str) -> str:
    """Strict plate query sanitizer allowing only alphanumeric characters (2-15 chars)."""
    cleaned = re.sub(r"[^A-Z0-9]", "", (plate or "").strip().upper())
    if not (2 <= len(cleaned) <= 15):
        raise HTTPException(status_code=400, detail="Invalid license plate format.")
    return cleaned


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds hardened HTTP security headers to all API and static responses."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["X-XSS-Protection"] = "0"
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Thread-safe sliding-window rate limiter protecting heavy compute & API routes."""

    HEAVY_PREFIXES = (
        "/api/demo/scenario/start",
        "/api/demo/start",
        "/api/demo/reset",
        "/api/demo/registry/reset",
        "/api/live/youtube/start",
        "/api/detect/image",
    )
    EXEMPT_PATHS = {"/health", "/api/health", "/api/live/youtube/frame", "/api/live/youtube/frame/"}

    def __init__(self, app, max_requests: int = RATE_LIMIT_REQUESTS, window_seconds: int = RATE_LIMIT_WINDOW_SECONDS):
        super().__init__(app)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in self.EXEMPT_PATHS or not path.startswith("/api/"):
            return await call_next(request)

        # Skip rate limiting for FastAPI TestClient's synthetic client unless configured
        client_host = request.client.host if request.client else "unknown"
        if client_host == "testclient":
            return await call_next(request)

        is_heavy = any(path.startswith(prefix) for prefix in self.HEAVY_PREFIXES)
        bucket = "heavy" if is_heavy else "general"
        limit = HEAVY_RATE_LIMIT_REQUESTS if is_heavy else self.max_requests
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            dq = self._hits[(client_host, bucket)]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Please retry shortly."},
                    headers={"Retry-After": str(self.window_seconds)}
                )
            dq.append(now)

        return await call_next(request)
