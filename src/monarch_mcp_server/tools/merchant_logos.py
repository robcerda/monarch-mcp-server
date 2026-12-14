"""Merchant logo tools: find merchants with no logo, and set a custom one.

Monarch's web app sets a custom merchant logo in three steps, mirrored here
(captured from app.monarch.com, web client v1.0.6593):

1. ``Common_GetCloudinaryUploadInfo`` with ``entityType: "merchant"`` returns
   an upload path (``info.path``, e.g. ``/v1_1/monarch-money/image/upload/``,
   relative to ``api.cloudinary.com``) plus a signed parameter set:
   ``timestamp``, ``folder``, ``signature``, ``api_key`` and ``upload_preset``.
2. The image is POSTed as multipart form data straight to that URL
   (Cloudinary). The JSON response carries the uploaded image's ``public_id``,
   e.g. ``production/merchant_logos/custom/<uuid>/<id>``.
3. ``Common_SetMerchantLogo`` attaches that public id to the merchant.

The signed parameters are sent back exactly as received, since the signature
covers them. The Cloudinary POST needs no Monarch credentials.

Every outbound request (image downloads, icon lookups, each redirect hop and
the Cloudinary upload) goes through ``PublicHTTPSTransport``. It sends only
https on port 443, to a host whose addresses are all public, and connects to
the exact address it checked. So a URL, a redirect or a page's icon link
cannot reach plain http, this machine or the local network. Images come only
from the network: there is no local-file source, and no third-party icon
service is consulted.
"""

import asyncio
import ipaddress
import logging
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx
from gql import gql

from monarch_mcp_server.app import mcp
from monarch_mcp_server.client import get_monarch_client
from monarch_mcp_server.helpers import (
    json_error,
    json_rejected,
    json_success,
    payload_errors,
)

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 5 * 1024 * 1024
# Icon <link> tags live in <head>, so only the start of a homepage is read.
MAX_PAGE_BYTES = 1024 * 1024
MAX_REDIRECTS = 5
FETCH_TIMEOUT = 20.0
UPLOAD_TIMEOUT = 60.0
# Some sites refuse an obviously scripted client, so present as Safari.
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)
# Canvas for circle-safe padding. The square inscribed in a circle spans
# 1/sqrt(2) ~= 70.7% of its diameter, so a mark scaled to that fraction of the
# canvas survives Monarch's circular crop untouched.
CIRCLE_CANVAS = 512
CIRCLE_INSET = 0.70
PREVIEW_DIR = Path(tempfile.gettempdir()) / "monarch-logo-previews"

# ---------------------------------------------------------------------------
# GraphQL constants (operation names and shapes match the web client)
# ---------------------------------------------------------------------------

GET_MERCHANT_LOGO_QUERY = gql(
    """
query Web_GetMerchantDetails($id: ID!) {
  merchant(id: $id) {
    id
    name
    logoUrl
    __typename
  }
}
"""
)

GET_CLOUDINARY_UPLOAD_INFO_MUTATION = gql(
    """
mutation Common_GetCloudinaryUploadInfo($input: GetLogoCloudinaryUploadInfoMutationInput!) {
  getCloudinaryUploadInfo(input: $input) {
    info {
      path
      requestParams {
        timestamp
        folder
        signature
        api_key
        upload_preset
        __typename
      }
      __typename
    }
    errors {
      fieldErrors {
        field
        messages
        __typename
      }
      message
      code
      __typename
    }
    __typename
  }
}
"""
)

SET_MERCHANT_LOGO_MUTATION = gql(
    """
mutation Common_SetMerchantLogo($input: SetMerchantLogoInput!) {
  setMerchantLogo(input: $input) {
    merchant {
      id
      name
      logoUrl
      __typename
    }
    errors {
      fieldErrors {
        field
        messages
        __typename
      }
      message
      code
      __typename
    }
    __typename
  }
}
"""
)

MERCHANT_AGGREGATES_QUERY = gql(
    """
query Common_GetMerchantLogoAggregates($filters: TransactionFilterInput) {
  byMerchant: aggregates(filters: $filters, groupBy: ["merchant"]) {
    groupBy {
      merchant {
        id
        name
        logoUrl
        __typename
      }
      __typename
    }
    summary {
      count
      sumExpense
      sumIncome
      __typename
    }
    __typename
  }
}
"""
)

# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------

_EXT_FOR_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/x-icon": ".ico",
}


def sniff_image(data: bytes) -> Optional[str]:
    """Return the MIME type of a raster image from its magic bytes, else None.

    Anything that is not a PNG, JPEG, GIF, WebP or ICO is refused before it is
    uploaded. SVG is deliberately excluded (it can carry script).
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    return None


def png_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Width and height from a PNG's IHDR chunk, without decoding it."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    return None


def _sips() -> Optional[str]:
    return shutil.which("sips")


def _run_sips(*args: str) -> str:
    proc = subprocess.run(
        [_sips(), *args], capture_output=True, text=True, check=True  # type: ignore[list-item]
    )
    return proc.stdout


def image_dimensions(data: bytes, mime: str) -> Optional[Tuple[int, int]]:
    """Best-effort dimensions: PNG header directly, anything else via sips."""
    dims = png_dimensions(data)
    if dims or not _sips():
        return dims
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"img{_EXT_FOR_MIME.get(mime, '.bin')}"
        src.write_bytes(data)
        try:
            out = _run_sips("-g", "pixelWidth", "-g", "pixelHeight", str(src))
        except (subprocess.CalledProcessError, OSError):
            return None
    w = re.search(r"pixelWidth:\s*(\d+)", out)
    h = re.search(r"pixelHeight:\s*(\d+)", out)
    return (int(w.group(1)), int(h.group(1))) if w and h else None


def pad_for_circle(data: bytes, mime: str, pad_color: str) -> bytes:
    """Scale the image into the circle's inscribed square and pad to a square.

    Uses macOS ``sips`` so the server needs no imaging dependency. Output is
    always PNG. Transparent regions of the source stay transparent; only the
    added margin takes ``pad_color``.
    """
    if not _sips():
        raise RuntimeError("circle_safe padding needs macOS 'sips', which was not found")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", pad_color):
        raise ValueError("pad_color must be a 6-digit hex colour such as FFFFFF")
    inner = round(CIRCLE_CANVAS * CIRCLE_INSET)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"src{_EXT_FOR_MIME.get(mime, '.bin')}"
        out = Path(tmp) / "logo.png"
        src.write_bytes(data)
        _run_sips("-s", "format", "png", str(src), "--out", str(out))
        _run_sips("-Z", str(inner), str(out))
        _run_sips(
            "--padToHeightWidth",
            str(CIRCLE_CANVAS),
            str(CIRCLE_CANVAS),
            "--padColor",
            pad_color.upper(),
            str(out),
        )
        return out.read_bytes()


# ---------------------------------------------------------------------------
# ICO to PNG
# ---------------------------------------------------------------------------

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_ICO_SIDE = 1024


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(kind + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)


def _encode_png(width: int, height: int, rows: List[bytes]) -> bytes:
    """Encode top-down 8-bit RGBA rows as a PNG (filter 0 on every row)."""
    raw = b"".join(b"\x00" + row for row in rows)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


def _bmp32_to_png(entry: bytes) -> bytes:
    """Decode a 32bpp ICO bitmap (BGRA, bottom-up, AND mask) to PNG."""
    header_size, width, double_height = struct.unpack("<Iii", entry[:12])
    height = abs(double_height) // 2
    if not (0 < width <= _MAX_ICO_SIDE and 0 < height <= _MAX_ICO_SIDE):
        raise ValueError(f"ICO image has implausible size {width}x{height}")
    row_len = width * 4
    pixels = entry[header_size : header_size + row_len * height]
    if len(pixels) < row_len * height:
        raise ValueError("ICO image data is truncated")
    mask_stride = ((width + 31) // 32) * 4
    mask = entry[header_size + row_len * height :]
    if len(mask) < mask_stride * height:
        mask = b""
    # Icons from before alpha channels leave alpha at 0 everywhere and mark
    # transparency in the 1-bit AND mask instead.
    has_alpha = any(pixels[3::4])

    rows = []
    for y in range(height):
        src = height - 1 - y  # bitmaps are stored bottom-up
        row = bytearray(pixels[src * row_len : (src + 1) * row_len])
        row[0::4], row[2::4] = row[2::4], row[0::4]  # BGRA -> RGBA
        if not has_alpha:
            mask_row = mask[src * mask_stride : (src + 1) * mask_stride]
            for x in range(width):
                hidden = mask_row and (mask_row[x // 8] >> (7 - x % 8)) & 1
                row[x * 4 + 3] = 0 if hidden else 255
        rows.append(bytes(row))
    return _encode_png(width, height, rows)


def _sips_to_png(data: bytes, ext: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"src{ext}"
        out = Path(tmp) / "out.png"
        src.write_bytes(data)
        _run_sips("-s", "format", "png", str(src), "--out", str(out))
        return out.read_bytes()


def gif_to_png(data: bytes) -> bytes:
    """Convert a GIF (first frame) to PNG with sips, or refuse clearly."""
    if not _sips():
        raise ValueError(
            "GIF images are converted to PNG before upload, which needs macOS "
            "'sips'. Use an image_url that serves a PNG or JPEG instead."
        )
    return _sips_to_png(data, ".gif")


def ico_to_png(data: bytes) -> bytes:
    """Convert an ICO to PNG, keeping the largest image in the file.

    Favicons are often the only image a domain lookup finds, and they usually
    hold several sizes. An entry that is already a PNG is returned unchanged,
    and 32bpp bitmaps (the common case) are decoded here, so neither needs
    sips. Older palette icons fall back to sips where it exists.
    """
    if len(data) < 6 or data[:4] != b"\x00\x00\x01\x00":
        raise ValueError("Not an ICO file")
    (count,) = struct.unpack("<H", data[4:6])
    entries = []
    for i in range(count):
        entry = data[6 + 16 * i : 22 + 16 * i]
        if len(entry) < 16:
            break
        width, height = entry[0] or 256, entry[1] or 256  # 0 means 256
        (bpp,) = struct.unpack("<H", entry[6:8])
        size, offset = struct.unpack("<II", entry[8:16])
        if size >= 8 and offset + size <= len(data):
            entries.append((width * height, bpp, data[offset : offset + size]))
    if not entries:
        raise ValueError("ICO file has no readable images")

    _, _, best = max(entries, key=lambda e: (e[0], e[1]))
    if best.startswith(_PNG_SIGNATURE):
        return best
    if len(best) < 40:
        raise ValueError("ICO image header is truncated")
    (bit_count,) = struct.unpack("<H", best[14:16])
    if bit_count == 32:
        return _bmp32_to_png(best)
    if not _sips():
        raise ValueError(
            f"This favicon is a {bit_count}-bit ICO, which needs macOS 'sips' to "
            "convert. Use an image_url that serves a PNG or JPEG instead."
        )
    return _sips_to_png(data, ".ico")


# ---------------------------------------------------------------------------
# Fetching and source resolution
# ---------------------------------------------------------------------------

_LINK_RE = re.compile(r"<link\b[^>]*>", re.I)
_ATTR_RE = re.compile(r"""([a-zA-Z:-]+)\s*=\s*("([^"]*)"|'([^']*)'|([^\s>]+))""")


def icon_candidates(html: str, base_url: str) -> List[str]:
    """Icon URLs declared in a page's <link> tags, best first.

    apple-touch-icon outranks plain icon (it is a large, padded PNG made for a
    rounded tile), then larger declared sizes win. SVG icons are skipped.
    """
    scored: List[Tuple[int, str]] = []
    for tag in _LINK_RE.findall(html):
        attrs = {
            m.group(1).lower(): (m.group(3) or m.group(4) or m.group(5) or "")
            for m in _ATTR_RE.finditer(tag)
        }
        rel = attrs.get("rel", "").lower().split()
        href = attrs.get("href")
        if not href:
            continue
        if "apple-touch-icon" in rel or "apple-touch-icon-precomposed" in rel:
            bonus, default_size = 10_000, 180
        elif "icon" in rel:
            bonus, default_size = 0, 16
        else:
            continue
        if href.lower().split("?")[0].endswith(".svg") or "svg" in attrs.get("type", ""):
            continue
        size_match = re.match(r"(\d+)x\d+", attrs.get("sizes", ""))
        size = int(size_match.group(1)) if size_match else default_size
        scored.append((bonus + size, urljoin(base_url, href)))
    seen, ordered = set(), []
    for _, url in sorted(scored, key=lambda s: -s[0]):
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


# ---------------------------------------------------------------------------
# Outbound requests: https to public addresses only
# ---------------------------------------------------------------------------


class BlockedRequestError(httpx.RequestError):
    """A request the fetch policy refuses, so it was never sent."""


# NAT64 (RFC 6052) embeds an IPv4 address that a NAT64 gateway connects to.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public_address(address: str) -> bool:
    """True only for a globally routable unicast address.

    IPv6 forms that carry an IPv4 address (IPv4-mapped, NAT64) are judged by
    the IPv4 address inside, so ``::ffff:127.0.0.1`` is not public.
    """
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


Resolver = Callable[[str, int], Awaitable[List[str]]]


async def _resolve(host: str, port: int) -> List[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return [str(info[4][0]) for info in infos]


class PublicHTTPSTransport(httpx.AsyncBaseTransport):
    """Send a request only over https, on port 443, to a public address.

    The host is resolved here, and the request is refused unless every
    address it resolves to is public. It is then sent to the first of those
    addresses, with the original Host header and the hostname as TLS SNI, so
    the certificate is still verified against the hostname. Connecting to
    the address that was checked, rather than resolving again, means a DNS
    answer that changes between check and connect (DNS rebinding) cannot
    redirect the connection.

    A client following redirects calls this once per hop, so every redirect
    target is checked the same way.

    Keep-alive is off. Connections are pooled by origin, which here is the
    IP address, so a kept connection could carry a request for a second
    hostname over a TLS session verified for the first.
    """

    def __init__(
        self,
        inner: Optional[httpx.AsyncBaseTransport] = None,
        resolver: Resolver = _resolve,
    ) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport(
            limits=httpx.Limits(max_keepalive_connections=0)
        )
        self._resolve = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme != "https":
            raise BlockedRequestError(
                "refused: only https URLs are fetched", request=request
            )
        if url.port not in (None, 443):
            raise BlockedRequestError(
                "refused: only the standard https port (443) is used", request=request
            )
        host = url.raw_host.decode("ascii")
        try:
            ipaddress.ip_address(host)
            is_literal = True
        except ValueError:
            is_literal = False
        if is_literal:
            addresses = [host]
        else:
            try:
                addresses = await self._resolve(host, 443)
            except OSError:
                addresses = []
        # A failed lookup gets the same message as a private address, so the
        # result cannot be used to learn which internal names exist.
        if not addresses or not all(is_public_address(a) for a in addresses):
            raise BlockedRequestError(
                f"refused: {host} does not resolve to public addresses only",
                request=request,
            )
        extensions = dict(request.extensions)
        if not is_literal:
            extensions["sni_hostname"] = host
        pinned = httpx.Request(
            request.method,
            url.copy_with(host=addresses[0].split("%")[0]),
            headers=request.headers,  # keeps Host: the original hostname
            stream=request.stream,
            extensions=extensions,
        )
        return await self._inner.handle_async_request(pinned)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _transport() -> httpx.AsyncBaseTransport:
    return PublicHTTPSTransport()


def public_client(timeout: float, **kwargs: Any) -> httpx.AsyncClient:
    """An httpx client whose every request goes through PublicHTTPSTransport.

    trust_env is off so proxy settings and ~/.netrc credentials from the
    environment play no part.
    """
    return httpx.AsyncClient(
        transport=_transport(), timeout=timeout, trust_env=False, **kwargs
    )


async def _read_capped(resp: httpx.Response, limit: int) -> Optional[bytes]:
    """The response body, or None once it passes ``limit`` bytes."""
    chunks, total = [], 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_head(resp: httpx.Response, limit: int) -> bytes:
    """Up to the first ``limit`` bytes of the body; the rest is not read."""
    chunks, total = [], 0
    async for chunk in resp.aiter_bytes():
        chunks.append(chunk)
        total += len(chunk)
        if total >= limit:
            break
    return b"".join(chunks)[:limit]


async def _fetch(http: httpx.AsyncClient, url: str) -> bytes:
    """GET a URL with a hard size cap."""
    async with http.stream("GET", url) as resp:
        resp.raise_for_status()
        data = await _read_capped(resp, MAX_IMAGE_BYTES)
        if data is None:
            raise ValueError(f"{url} exceeds {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
        return data


def _require_https(url: str) -> None:
    if urlparse(url).scheme != "https":
        raise ValueError("image_url must be an https:// URL")


class IconResolutionError(ValueError):
    """No candidate icon for a domain was usable; carries per-URL reasons."""

    def __init__(
        self, message: str, homepage: Dict[str, Any], sources_tried: List[Dict[str, Any]]
    ) -> None:
        super().__init__(message)
        self.homepage = homepage
        self.sources_tried = sources_tried


def _network_reason(exc: Exception) -> str:
    if isinstance(exc, BlockedRequestError):
        return str(exc)
    # Name the type: a timeout's str() is empty, which hides the cause.
    detail = str(exc)
    return f"request failed: {type(exc).__name__}" + (f" ({detail})" if detail else "")


async def _try_candidate(
    http: httpx.AsyncClient, url: str
) -> Tuple[Optional[bytes], Optional[str], Dict[str, Any]]:
    """Fetch one candidate icon. Returns (data, mime, diagnostic entry)."""
    entry: Dict[str, Any] = {"url": url, "status": None, "result": ""}
    ctype = ""
    try:
        async with http.stream("GET", url) as resp:
            entry["status"] = resp.status_code
            if str(resp.url) != url:
                entry["final_url"] = str(resp.url)
            if resp.status_code >= 400:
                entry["result"] = f"HTTP {resp.status_code}"
                return None, None, entry
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype == "text/html":
                entry["result"] = f"non-image content type {ctype}"
                return None, None, entry
            length = resp.headers.get("content-length", "")
            if length.isdigit() and int(length) > MAX_IMAGE_BYTES:
                entry["result"] = f"larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB"
                return None, None, entry
            data = await _read_capped(resp, MAX_IMAGE_BYTES)
            if data is None:
                entry["result"] = f"larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB"
                return None, None, entry
    except httpx.HTTPError as exc:
        entry["result"] = _network_reason(exc)
        return None, None, entry
    mime = sniff_image(data)
    if not mime:
        entry["result"] = (
            "not a PNG, JPEG, GIF, WebP or ICO image"
            + (f" (content type {ctype})" if ctype else "")
        )
        return None, None, entry
    entry["result"] = "used"
    return data, mime, entry


_DOMAIN_RE = re.compile(r"[^\s/@:?#\\]+\.[^\s/@:?#\\]+")


async def resolve_from_domain(
    http: httpx.AsyncClient, domain: str
) -> Tuple[bytes, str, str, List[Dict[str, Any]]]:
    """Find a usable icon for a domain. Returns (bytes, mime, url, tried).

    Tries the icons the homepage declares, then the site's own
    /apple-touch-icon.png and /favicon.ico. Each entry in ``tried`` records
    the URL, its HTTP status (None when no response came back) and the
    result: "used", or why it was rejected. On failure an
    IconResolutionError carries the same list plus the homepage fetch, so a
    caller can see e.g. a site refusing scripted clients.
    """
    host = re.sub(r"^https?://", "", domain.strip(), flags=re.I).split("/")[0]
    if not _DOMAIN_RE.fullmatch(host):
        raise ValueError(f"'{domain}' does not look like a domain")
    home = f"https://{host}/"
    homepage: Dict[str, Any] = {"url": home, "status": None, "result": ""}
    candidates: List[str] = []
    try:
        async with http.stream("GET", home) as page:
            homepage["status"] = page.status_code
            if page.status_code < 400:
                head = await _read_head(page, MAX_PAGE_BYTES)
                text = head.decode(page.charset_encoding or "utf-8", errors="replace")
                links = icon_candidates(text, str(page.url))
                candidates += links
                homepage["result"] = f"HTTP {page.status_code}; {len(links)} icon links"
            else:
                homepage["result"] = f"HTTP {page.status_code}; no icon links read"
    except httpx.HTTPError as exc:
        homepage["result"] = _network_reason(exc)
    logger.info("set_merchant_logo: homepage %s: %s", home, homepage["result"])
    candidates += [urljoin(home, "/apple-touch-icon.png"), urljoin(home, "/favicon.ico")]
    tried: List[Dict[str, Any]] = []
    for url in dict.fromkeys(candidates):
        data, mime, entry = await _try_candidate(http, url)
        tried.append(entry)
        if data is not None and mime:
            return data, mime, url, tried
    raise IconResolutionError(
        f"No usable raster icon found for {host}", homepage, tried
    )


async def load_source(image_url: Optional[str], domain: Optional[str]) -> Dict[str, Any]:
    """Resolve exactly one source into validated image bytes."""
    sources = [s for s in (image_url, domain) if s]
    if len(sources) != 1:
        raise ValueError("Provide exactly one of image_url or domain")

    async with public_client(
        FETCH_TIMEOUT,
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        headers={"User-Agent": BROWSER_UA},
    ) as http:
        if image_url:
            _require_https(image_url)
            data = await _fetch(http, image_url)
            mime = sniff_image(data)
            if not mime:
                raise ValueError(
                    "image_url did not return a PNG, JPEG, GIF, WebP or ICO image "
                    "(signed CDN links such as Instagram's expire; copy a fresh one)"
                )
            return {"data": data, "mime": mime, "source": image_url, "tried": []}

        data, mime, url, tried = await resolve_from_domain(http, domain)  # type: ignore[arg-type]
        return {"data": data, "mime": mime, "source": url, "tried": tried}


CLOUDINARY_API_BASE = "https://api.cloudinary.com"


def cloudinary_upload_url(path: Optional[str]) -> str:
    """Turn Monarch's ``info.path`` into the Cloudinary upload URL.

    Monarch returns a path relative to Cloudinary's API host
    (``/v1_1/monarch-money/image/upload/``), which is joined to
    ``api.cloudinary.com``. A full URL is accepted too, but only https on a
    cloudinary.com host, so the image and signed params cannot be sent
    anywhere else.
    """
    if path and path.startswith("/") and not path.startswith("//"):
        url = CLOUDINARY_API_BASE + path
    else:
        url = path or ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (
        host == "cloudinary.com" or host.endswith(".cloudinary.com")
    ):
        raise RuntimeError(f"Unexpected upload path from Monarch: {path!r}")
    return url


async def upload_to_cloudinary(info: Dict[str, Any], data: bytes, mime: str) -> str:
    """POST the image to the signed upload URL and return its public_id."""
    url = cloudinary_upload_url(info.get("path"))
    params = {
        k: str(v)
        for k, v in (info.get("requestParams") or {}).items()
        if k != "__typename" and v is not None
    }
    filename = f"logo{_EXT_FOR_MIME.get(mime, '.png')}"
    async with public_client(UPLOAD_TIMEOUT) as http:
        resp = await http.post(url, data=params, files={"file": (filename, data, mime)})
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400 or not body.get("public_id"):
        detail = (body.get("error") or {}).get("message") if isinstance(body, dict) else None
        raise RuntimeError(
            f"Image upload failed (HTTP {resp.status_code}): {detail or resp.text[:300]}"
        )
    return body["public_id"]


def _write_preview(merchant_id: str, data: bytes, mime: str) -> str:
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    path = PREVIEW_DIR / f"{merchant_id}{_EXT_FOR_MIME.get(mime, '.png')}"
    path.write_bytes(data)
    return str(path)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def find_merchants_missing_logos(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    include_with_logos: bool = False,
    spending_only: bool = True,
    limit: int = 50,
    min_transactions: int = 1,
) -> str:
    """
    List merchants that have no logo, ranked by how many transactions use them.

    Built on Monarch's transaction aggregates grouped by merchant, so only
    merchants with at least one transaction in the window appear. Merchants
    you renamed or created yourself are the usual ones without a logo, since
    they lose Monarch's automatic brand match.

    By default only transactions in expense categories are counted, so
    transfers, card payments, deposits, interest, paychecks and brokerage
    journal entries (which are not vendors and gain nothing from a logo) drop
    out. Counts and totals then cover spending only.

    Args:
        start_date: Optional window start, YYYY-MM-DD. Omit for all time.
        end_date: Optional window end, YYYY-MM-DD.
        include_with_logos: Also return merchants that already have a logo.
        spending_only: Count only transactions in expense-type categories
            (default True). Set False to include income and transfer merchants.
        limit: Maximum merchants to return (default 50), most transactions
            first. Keeps the response under the MCP result size limit.
        min_transactions: Skip merchants with fewer transactions than this
            (default 1). Applied before the limit.

    Returns:
        merchants: compact rows with merchant_id, name, transaction_count and
        sum_expense; sum_income only when non-zero and logo_url only when set.
        merchants_with_logo / merchants_without_logo count every merchant in
        the window. total_matching is how many rows passed min_transactions;
        truncated says whether the limit cut that list.

    Example:
        find_merchants_missing_logos(start_date="2026-01-01")
    """
    try:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        filters: Dict[str, Any] = {}
        if start_date:
            filters["startDate"] = start_date
        if end_date:
            filters["endDate"] = end_date

        client = await get_monarch_client()
        if spending_only:
            cats = await client.get_transaction_categories()
            expense_ids = [
                c["id"]
                for c in (cats or {}).get("categories") or []
                if c.get("id") and ((c.get("group") or {}).get("type") == "expense")
            ]
            if not expense_ids:
                # An empty categories filter means "all categories" to Monarch,
                # which would bring transfers and income straight back.
                return json_success(
                    {
                        "spending_only": True,
                        "merchants_with_logo": 0,
                        "merchants_without_logo": 0,
                        "total_matching": 0,
                        "count": 0,
                        "truncated": False,
                        "merchants": [],
                        "message": "No expense categories found",
                    }
                )
            filters["categories"] = expense_ids

        result = await client.gql_call(
            operation="Common_GetMerchantLogoAggregates",
            graphql_query=MERCHANT_AGGREGATES_QUERY,
            variables={"filters": filters},
        )

        rows: List[Dict[str, Any]] = []
        with_logo = without_logo = 0
        for agg in result.get("byMerchant") or []:
            merchant = (agg.get("groupBy") or {}).get("merchant")
            if not merchant or not merchant.get("id"):
                continue
            summary = agg.get("summary") or {}
            has_logo = bool(merchant.get("logoUrl"))
            with_logo += has_logo
            without_logo += not has_logo
            if has_logo and not include_with_logos:
                continue
            count = summary.get("count") or 0
            if count < min_transactions:
                continue
            # Compact rows: 600+ merchants with every field overflowed the
            # MCP result limit, so omit fields that carry no information.
            row: Dict[str, Any] = {
                "merchant_id": merchant["id"],
                "name": merchant.get("name"),
                "transaction_count": count,
                "sum_expense": summary.get("sumExpense"),
            }
            if summary.get("sumIncome"):
                row["sum_income"] = summary["sumIncome"]
            if merchant.get("logoUrl"):
                row["logo_url"] = merchant["logoUrl"]
            rows.append(row)
        rows.sort(key=lambda r: -r["transaction_count"])
        shown = rows[:limit]
        return json_success(
            {
                "spending_only": spending_only,
                "merchants_with_logo": with_logo,
                "merchants_without_logo": without_logo,
                "total_matching": len(rows),
                "count": len(shown),
                "truncated": len(rows) > len(shown),
                "merchants": shown,
            }
        )
    except Exception as e:
        return json_error("find_merchants_missing_logos", e)


@mcp.tool()
async def set_merchant_logo(
    merchant_id: str,
    image_url: Optional[str] = None,
    domain: Optional[str] = None,
    circle_safe: bool = False,
    pad_color: str = "FFFFFF",
    dry_run: bool = True,
) -> str:
    """
    Set a custom logo on a merchant. Dry run by default.

    Give exactly one image source:
      - image_url: any https image, e.g. a brand's Instagram profile picture
        (already composed for a circle, which suits Monarch's round crop).
        Instagram and similar CDN links are signed and expire, so use a
        freshly copied one.
      - domain: e.g. "example.com". Resolves the site's apple-touch-icon, then
        its largest declared icon, then /apple-touch-icon.png, then
        /favicon.ico (low resolution, last resort).

    Every request, including each redirect, must be https on port 443 to a
    host that resolves only to public addresses; anything else is refused
    without being sent.

    ICO images (favicons) are always converted to PNG before upload, using
    the largest size the file contains, since Monarch refuses ICO. GIFs are
    converted to PNG too (needs macOS sips). If a domain yields nothing
    usable, the error lists every URL tried with its HTTP status or the
    reason it was rejected.

    With dry_run=True (the default) nothing is uploaded or changed: the tool
    resolves and validates the image, writes a preview file you can open in
    Quick Look, and reports the merchant's current logo. Call again with
    dry_run=False to upload it and attach it to the merchant. Replacing a logo
    is reversible by setting another one.

    Args:
        merchant_id: Monarch merchant ID (from find_merchants_missing_logos,
            get_merchant, or transaction listings).
        image_url: https URL of the image.
        domain: Website domain to pull an icon from.
        circle_safe: Shrink the image into the circle's inscribed square and
            pad it to a 512x512 square, so a square logo is not clipped by
            the round crop. Leave off for images already made for a circle.
        pad_color: 6-digit hex colour for the padding margin (default white).
        dry_run: Validate and preview only (default True).

    Returns:
        Merchant name, previous and resulting logo URL, image source, MIME
        type, size, dimensions and (for dry runs) the preview file path.

    Example:
        set_merchant_logo(merchant_id="123456789012345678",
                          domain="example.com", circle_safe=True)
    """
    try:
        client = await get_monarch_client()
        current = await client.gql_call(
            operation="Web_GetMerchantDetails",
            graphql_query=GET_MERCHANT_LOGO_QUERY,
            variables={"id": merchant_id},
        )
        merchant = current.get("merchant")
        if not merchant:
            return json_success(
                {"success": False, "message": f"No merchant found with ID {merchant_id}"}
            )

        loaded = await load_source(image_url, domain)
        data, mime = loaded["data"], loaded["mime"]
        # Monarch's Cloudinary preset rejects ICO outright ("Image file format
        # ico not allowed", HTTP 400) and GIF is unconfirmed, so both always go
        # up as PNG, padded or not. Converting here, before the dry-run
        # return, keeps the preview and reported type identical to the upload.
        if mime == "image/x-icon":
            data = await asyncio.to_thread(ico_to_png, data)
            mime = "image/png"
        elif mime == "image/gif":
            data = await asyncio.to_thread(gif_to_png, data)
            mime = "image/png"
        # Measure before padding: circle_safe always yields a 512 canvas, so
        # the padded size says nothing about how sharp the source was.
        src_dims = await asyncio.to_thread(image_dimensions, data, mime)
        if circle_safe:
            data = await asyncio.to_thread(pad_for_circle, data, mime, pad_color)
            mime = "image/png"
            dims = await asyncio.to_thread(image_dimensions, data, mime)
        else:
            dims = src_dims

        report: Dict[str, Any] = {
            "merchant_id": merchant_id,
            "merchant_name": merchant.get("name"),
            "previous_logo_url": merchant.get("logoUrl"),
            "source": loaded["source"],
            "sources_tried": loaded["tried"] or None,
            "mime_type": mime,
            "bytes": len(data),
            "source_dimensions": f"{src_dims[0]}x{src_dims[1]}" if src_dims else None,
            "dimensions": f"{dims[0]}x{dims[1]}" if dims else None,
            "circle_safe": circle_safe,
        }
        if src_dims and min(src_dims) < 128:
            report["warning"] = (
                f"Source image is only {src_dims[0]}x{src_dims[1]}; it will look "
                "soft in Monarch. A larger source (apple-touch-icon or a profile "
                "picture via image_url) is better."
            )

        if dry_run:
            report["dry_run"] = True
            report["preview_path"] = await asyncio.to_thread(
                _write_preview, merchant_id, data, mime
            )
            return json_success(report)

        info_result = await client.gql_call(
            operation="Common_GetCloudinaryUploadInfo",
            graphql_query=GET_CLOUDINARY_UPLOAD_INFO_MUTATION,
            variables={"input": {"entityType": "merchant"}},
        )
        errors = payload_errors(info_result, "getCloudinaryUploadInfo")
        if errors:
            return json_rejected("set_merchant_logo", errors)
        info = (info_result.get("getCloudinaryUploadInfo") or {}).get("info") or {}

        public_id = await upload_to_cloudinary(info, data, mime)

        set_result = await client.gql_call(
            operation="Common_SetMerchantLogo",
            graphql_query=SET_MERCHANT_LOGO_MUTATION,
            variables={
                "input": {"merchantId": merchant_id, "cloudinaryPublicId": public_id}
            },
        )
        errors = payload_errors(set_result, "setMerchantLogo")
        if errors:
            return json_rejected("set_merchant_logo", errors)

        updated = (set_result.get("setMerchantLogo") or {}).get("merchant") or {}
        report.update(
            {
                "success": True,
                "dry_run": False,
                "cloudinary_public_id": public_id,
                "logo_url": updated.get("logoUrl"),
            }
        )
        return json_success(report)
    except IconResolutionError as e:
        return json_error(
            "set_merchant_logo",
            e,
            {"homepage": e.homepage, "sources_tried": e.sources_tried},
        )
    except Exception as e:
        return json_error("set_merchant_logo", e)
