#!/usr/bin/env python3
"""Unix-socket reverse proxy in front of fnOS trim.music.

Features:
1. Transparently proxies /var/run/trim_music.socket -> /var/run/trim_music_upstream.socket
   with a 5s watchdog and clean restore on exit.
2. Also exposes loopback HTTP 127.0.0.1:18666 so OwnTone can stream online tracks
   and unindexed local tracks seamlessly.
3. AirPlay 2 multi-room orchestration via OwnTone (/music/api/ext/airplay/*):
   synchronized playback across selected AirPlay receivers.
4. Multi-source online music search, preview stream, and download-to-specified-dir
   (/music/api/ext/online/*, /music/api/ext/dirs*) with auto permission repair and
   trim.music + OwnTone rescan.
5. Read-only music.db quality/metadata audit and missing cover/lyric enrichment
   (/music/api/ext/library/*).
6. Injects /music/api/ext/overlay.js into HTML responses (COOP/COEP safe).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import signal
import time
import unicodedata
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import httpx
from typing import Any

from music_index import MusicIndexCache, list_music_dirs, load_origin_cache, save_version_mark
from online_music import (
    DEFAULT_MUSIC_ROOT,
    base_song_title,
    same_song,
    delete_local_track_files,
    download_to_directory,
    enrich_local_track,
    ensure_music_dir,
    ensure_stream_cached,
    ensure_stream_started,
    fetch_netease_cover_meta,
    fetch_official_metadata,
    discover_similar_tracks_ai,
    discover_similar_tracks_graph,
    find_similar_tracks,
    flush_preview_meta_cache,
    get_cached_track,
    get_preview_meta,
    invalidate_cached_track,
    prewarm_online_resolver,
    probe_online_stream,
    prune_stream_cache,
    publish_staged_download,
    replace_local_track,
    stage_online_download,
    resolve_online_track_fast_async,
    scan_library_upgrades,
    search_online,
    search_online_fast,
    strip_lyric_ads,
    verify_tracks_origin_netease,
)
from online_channels import (
    VIRTUAL_PLAYLISTS,
    _get_client as _get_channels_http_client,
    same_credit, _norm_artist_tokens,
    _norm_match_key,
    _norm_title_only,
    _strip_ost_subtitle,
    _prune_img_cache,
    close_shared_client,
    fetch_album_detail,
    fetch_album_detail_by_query,
    fetch_artist_albums,
    fetch_artist_albums_by_name,
    fetch_artist_detail,
    fetch_artist_detail_by_name,
    fetch_artists_by_region,
    fetch_channels_home,
    fetch_netease_lyric,
    fetch_new_songs,
    fetch_playlist_detail,
    fetch_playlists_by_cat,
    fetch_proxied_image,
    get_online_album_cover,
    get_online_album_query,
    get_online_artist_meta,
    get_online_artist_name,
    get_virtual_playlist_cover,
    get_virtual_track,
    is_allowed_img_url,
    register_online_album_query,
    register_online_artist_name,
    search_online_artists,
)
from owntone_client import OwnToneClient
from signer import build_authx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [music-proxy] %(levelname)s %(message)s",
)
log = logging.getLogger("music_proxy")

LISTEN_SOCK = "/var/run/trim_music.socket"
UPSTREAM_SOCK = "/var/run/trim_music_upstream.socket"
INTERNAL_HTTP_HOST = "127.0.0.1"
INTERNAL_HTTP_PORT = 18666

OVERLAY_JS_PATH = str(Path(__file__).with_name("overlay.js"))
NATIVE_MAC_NAME = "本机 Mac"
MAC_BRIDGE_NAME = "Mac 本机音箱"
COVER_ROOT = os.environ.get("FNOS_MUSIC_COVER_ROOT", "/vol1/@appmeta/trim.music/cover")
_HEX_GUID_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
_COVER_TYPES = ("album", "artist", "track", "playlist")


def _sniff_image_ctype(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


def _resolve_local_cover(cover_id: str, preferred_type: str = "album", width: str = "400") -> str | None:
    if not _HEX_GUID_RE.match(cover_id):
        return None
    cg = cover_id.lower()
    sub = cg[:2]
    type_order = [preferred_type] if preferred_type in _COVER_TYPES else []
    for t in _COVER_TYPES:
        if t not in type_order:
            type_order.append(t)
    w_order = []
    if width in ("120", "160", "400", "600"):
        w_order.append(f"_w{width}.jpg")
    for sfx in ("_w400.jpg", "_w160.jpg", "_w600.jpg", "_w120.jpg", ""):
        if sfx not in w_order:
            w_order.append(sfx)
    for t in type_order:
        base_dir = os.path.join(COVER_ROOT, t, sub)
        if not os.path.isdir(base_dir):
            continue
        for sfx in w_order:
            candidate = os.path.join(base_dir, f"{cg}{sfx}")
            if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                return candidate
    return None

HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
})


_RE_RANK_PUNCT = re.compile(r"[\s\u3000/_\-·,，、&+()（）\[\]【】'\"`!！?？:：;；.。]+")
_RE_RANK_PAREN = re.compile(r"\s*[\(\[（【][^\)\]）】]*[\)\]）】]")


def _rank_search_tracks(items: list[dict[str, Any]], query_text: str) -> list[dict[str, Any]]:
    """Re-rank merged local + online search results by relevance so exact hits always lead."""
    q_raw = unicodedata.normalize("NFKC", (query_text or "").strip()).lower()
    if not q_raw or len(items) <= 1:
        return items
    q_norm = re.sub(r"\s+", " ", q_raw).strip()
    q_compact = _RE_RANK_PUNCT.sub("", q_norm)
    q_tokens = [tok for tok in re.split(r"[^0-9a-z\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+", q_norm) if tok]

    def _score(idx: int, t: dict[str, Any]) -> tuple[int, int, int, int]:
        title_raw = unicodedata.normalize("NFKC", str(t.get("title") or "")).lower()
        title_norm = re.sub(r"\s+", " ", title_raw).strip()
        title_base = re.sub(r"\s+", " ", _RE_RANK_PAREN.sub("", title_raw)).strip() or title_norm
        title_compact = _RE_RANK_PUNCT.sub("", title_norm)
        title_base_compact = _RE_RANK_PUNCT.sub("", title_base)
        ar_str = " ".join(
            unicodedata.normalize("NFKC", str(a.get("name") or "")).lower()
            for a in (t.get("artists") or [])
            if isinstance(a, dict) and a.get("name")
        )
        al_str = unicodedata.normalize("NFKC", str((t.get("album") or {}).get("name") or "")).lower() if isinstance(t.get("album"), dict) else ""
        combined = f"{title_norm} {ar_str}"
        combined_compact = _RE_RANK_PUNCT.sub("", combined)
        guid = str(t.get("guid") or "")
        is_local = 1 if (guid and not guid.startswith(("fnos-preview-", "fnos-ch-"))) else 0

        tier = 0
        sub = 0
        if q_norm == title_norm or q_norm == title_base or (q_compact and (q_compact == title_compact or q_compact == title_base_compact)):
            tier = 100
            # Exact title without extra subtitle/remix suffix beats extended editions slightly
            sub = 1 if q_norm == title_norm else 0
        elif q_tokens and title_base_compact and title_base_compact in q_compact and len(title_base_compact) >= 2:
            # Query contains full title + probably artist (e.g., "move your body sia")
            rem_compact = q_compact.replace(title_base_compact, "", 1)
            ar_compact = _RE_RANK_PUNCT.sub("", ar_str)
            sub = 1 if title_norm == title_base else 0
            if rem_compact and (rem_compact in ar_compact or ar_compact in rem_compact):
                tier = 95
            else:
                tier = 85
        elif title_norm.startswith(q_norm) or (q_compact and title_compact.startswith(q_compact)):
            tier = 80
        elif q_norm in title_norm or (q_compact and q_compact in title_compact):
            tier = 70
        elif q_tokens and all(tok in combined for tok in q_tokens):
            tier = 55
        elif q_norm in ar_str or q_norm in al_str or (q_compact and q_compact in _RE_RANK_PUNCT.sub("", ar_str)):
            tier = 35
        elif q_tokens:
            hits = sum(1 for tok in q_tokens if tok in combined or (len(tok) >= 2 and tok in combined_compact))
            if hits > 0:
                tier = 20 + int(10 * hits / len(q_tokens))
        return (tier, is_local, sub, -idx)

    return [item for _, item in sorted(enumerate(items), key=lambda pair: _score(pair[0], pair[1]), reverse=True)]


_MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024


class _BodyTooLargeError(ValueError):
    pass


async def _read_http_request(
    reader: asyncio.StreamReader,
) -> tuple[str, str, list[tuple[str, str]], bytes] | None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionResetError, EOFError):
        return None
    header_text = head[:-4].decode("latin1")
    lines = header_text.split("\r\n")
    if not lines:
        return None
    parts = lines[0].split(" ", 2)
    if len(parts) < 2:
        return None
    method, target = parts[0], parts[1]
    headers: list[tuple[str, str]] = []
    content_length = 0
    chunked = False
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        kl = k.strip().lower()
        vs = v.strip()
        headers.append((k.strip(), vs))
        if kl == "content-length":
            try:
                content_length = int(vs)
            except ValueError:
                pass
        elif kl == "transfer-encoding" and "chunked" in vs.lower():
            chunked = True

    body = b""
    if chunked:
        chunks: list[bytes] = []
        total = 0
        while True:
            sz_line = await reader.readline()
            sz_str = sz_line.strip().split(b";", 1)[0]
            sz = int(sz_str, 16)
            if sz == 0:
                while True:
                    trailer = await reader.readline()
                    if trailer in (b"\r\n", b""):
                        break
                break
            total += sz
            if total > _MAX_REQUEST_BODY_BYTES:
                raise _BodyTooLargeError("请求体过大")
            chunks.append(await reader.readexactly(sz))
            await reader.readexactly(2)
        body = b"".join(chunks)
    elif content_length > 0:
        if content_length > _MAX_REQUEST_BODY_BYTES:
            raise _BodyTooLargeError("请求体过大")
        body = await reader.readexactly(content_length)
    return method, target, headers, body


_STATUS_REASONS = {
    200: "OK",
    204: "No Content",
    206: "Partial Content",
    302: "Found",
    304: "Not Modified",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    409: "Conflict",
    413: "Payload Too Large",
    415: "Unsupported Media Type",
    416: "Range Not Satisfiable",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


def _encode_header_line(k: str, v: str) -> bytes:
    line = f"{k}: {v}\r\n"
    try:
        return line.encode("latin1")
    except UnicodeEncodeError:
        return line.encode("utf-8")


def _is_desktop_web_client(raw_headers: list[tuple[str, str]]) -> bool:
    hdrs = {k.lower(): v for k, v in raw_headers}
    ua = hdrs.get("user-agent", "").lower()
    if hdrs.get("sec-ch-ua-mobile", "").strip() == "?1":
        return False
    if not ua or "mozilla/5.0" not in ua:
        return False
    if any(tok in ua for tok in ("iphone", "ipad", "ipod", "android", "mobile", "tablet", "cfnetwork", "dart", "okhttp", "alamofire")):
        return False
    return any(tok in ua for tok in ("macintosh", "windows nt", "x11; linux", "cros "))


def _build_download_disposition(title: str, artist: str, ext: str) -> str:
    safe_ext = re.sub(r"[^a-zA-Z0-9]+", "", ext or "mp3") or "mp3"
    full_name = f"{artist} - {title}.{safe_ext}" if artist else f"{title or 'track'}.{safe_ext}"
    full_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", full_name).strip(" .") or f"track.{safe_ext}"
    ascii_fallback = re.sub(r"[^\x20-\x7e]", "_", full_name).replace('"', "_")
    if not ascii_fallback.strip("_."):
        ascii_fallback = f"track.{safe_ext}"
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\x27\x27{quote(full_name)}'



async def _write_http_response(
    writer: asyncio.StreamWriter,
    status: int,
    headers: list[tuple[str, str]],
    body: bytes,
) -> None:
    reason = _STATUS_REASONS.get(status, "OK")
    explicit_cl: str | None = None
    for k, v in headers:
        if k.lower() == "content-length":
            explicit_cl = str(v)
    out_hdrs = [
        (k, v)
        for k, v in headers
        if k.lower() not in HOP_HEADERS and k.lower() != "content-length"
    ]
    if body:
        out_hdrs.append(("Content-Length", str(len(body))))
    elif explicit_cl is not None:
        if explicit_cl != "":
            out_hdrs.append(("Content-Length", explicit_cl))
    else:
        out_hdrs.append(("Content-Length", "0"))
    out_hdrs.append(("Connection", "close"))
    buf = [f"HTTP/1.1 {status} {reason}\r\n".encode("latin1")]
    for k, v in out_hdrs:
        buf.append(_encode_header_line(k, v))
    buf.append(b"\r\n")
    buf.append(body)
    writer.write(b"".join(buf))
    await writer.drain()


async def _write_json_response(
    writer: asyncio.StreamWriter, status: int, data: object
) -> None:
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    await _write_http_response(
        writer,
        status,
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Cache-Control", "no-store"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
        ],
        raw,
    )


def _parse_byte_range(req_headers: list[tuple[str, str]], total: int) -> tuple[int, int, int, bool]:
    """Return (status, start, end, invalid_range)."""
    range_hdr = ""
    for k, v in req_headers:
        if k.lower() == "range":
            range_hdr = v
            break
    start = 0
    end = total - 1
    status = 200
    if range_hdr.startswith("bytes="):
        m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
        if m:
            s_str, e_str = m.group(1), m.group(2)
            if s_str:
                start = int(s_str)
                end = min(int(e_str), total - 1) if e_str else total - 1
            elif e_str:
                start = max(0, total - int(e_str))
                end = total - 1
            if start > end or start >= total:
                return (416, 0, -1, True)
            status = 206
    return (status, start, end, False)


async def _serve_file_range(
    writer: asyncio.StreamWriter,
    file_path: str,
    req_headers: list[tuple[str, str]],
    content_type: str | None = None,
    extra_headers: list[tuple[str, str]] | None = None,
    head_only: bool = False,
    cache_control: str = "no-store",
    etag: str | None = None,
) -> None:
    if not os.path.isfile(file_path):
        await _write_json_response(writer, 404, {"error": "file not found"})
        return
    size = os.path.getsize(file_path)
    ctype = content_type or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    inm = next((v.strip() for k, v in req_headers if k.lower() == "if-none-match"), "")
    has_range = any(k.lower() == "range" and v.strip() for k, v in req_headers)
    if etag and inm and (inm == etag or inm == f"W/{etag}" or inm == "*") and (not has_range or head_only):
        hdrs_304 = [("Cache-Control", cache_control), ("ETag", etag)]
        if extra_headers:
            hdrs_304.extend(extra_headers)
        await _write_http_response(writer, 304, hdrs_304, b"")
        return

    status, start, end, invalid = _parse_byte_range(req_headers, size)
    if invalid:
        await _write_http_response(writer, 416, [("Content-Range", f"bytes */{size}")], b"")
        return

    length = max(0, end - start + 1)
    hdrs = [
        ("Content-Type", ctype),
        ("Accept-Ranges", "bytes"),
        ("Cross-Origin-Resource-Policy", "same-origin"),
        ("Cache-Control", cache_control),
    ]
    if etag:
        hdrs.append(("ETag", etag))
    if extra_headers:
        hdrs.extend(extra_headers)
    if status == 206:
        hdrs.append(("Content-Range", f"bytes {start}-{end}/{size}"))
    hdrs.append(("Content-Length", str(length)))
    hdrs.append(("Connection", "close"))

    reason = "Partial Content" if status == 206 else "OK"
    head = [f"HTTP/1.1 {status} {reason}\r\n".encode("latin1")]
    for k, v in hdrs:
        head.append(_encode_header_line(k, v))
    head.append(b"\r\n")
    writer.write(b"".join(head))
    await writer.drain()

    if head_only:
        return

    fh = await asyncio.to_thread(open, file_path, "rb")
    try:
        if start > 0:
            await asyncio.to_thread(fh.seek, start)
        remaining = length
        while remaining > 0:
            chunk = await asyncio.to_thread(fh.read, min(262144, remaining))
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
            remaining -= len(chunk)
    finally:
        await asyncio.to_thread(fh.close)


async def _stream_upstream_response(
    writer: asyncio.StreamWriter, up_resp: httpx.Response
) -> None:
    hop_bytes = {h.encode("ascii") for h in HOP_HEADERS}
    reason = _STATUS_REASONS.get(up_resp.status_code, "OK")
    head = [f"HTTP/1.1 {up_resp.status_code} {reason}\r\n".encode("latin1")]
    for raw_k, raw_v in up_resp.headers.raw:
        if raw_k.lower() in hop_bytes:
            continue
        head.append(raw_k + b": " + raw_v + b"\r\n")
    head.append(b"Connection: close\r\n\r\n")
    writer.write(b"".join(head))
    await writer.drain()
    async for chunk in up_resp.aiter_raw(65536):
        writer.write(chunk)
        await writer.drain()


def _forward_headers(raw_headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for k, v in raw_headers:
        kl = k.lower()
        if kl in HOP_HEADERS or kl == "host":
            continue
        out.append((k, v))
    out.append(("Host", "localhost"))
    return out


_UPGRADE_JOB_PATH = Path("/var/lib/fnos-music-ext/upgrade_job.json")


def _load_upgrade_job() -> dict[str, Any] | None:
    try:
        job = json.loads(_UPGRADE_JOB_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(job, dict):
        return None
    if job.get("phase") in ("upgrading", "scanning"):
        job.update(phase="interrupted", current=None)
    return job


def _save_upgrade_job(job: dict[str, Any]) -> None:
    path = _UPGRADE_JOB_PATH
    staged = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fh:
            staged = Path(fh.name)
            json.dump(job, fh, ensure_ascii=False)
        staged.replace(path)
    except OSError:
        log.warning("Could not save music upgrade progress", exc_info=True)
    finally:
        if staged:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                log.warning("Could not remove temporary upgrade progress file", exc_info=True)


_VIRTUAL_PINNED_TTL_SEC = 7200.0
_VIRTUAL_PINNED_MAX = 400
_VIRTUAL_LYRICS_MAX = 1000


def _matching_sources(rows, title, artists):
    wanted = _norm_title_only(_strip_ost_subtitle(title))
    credits = _norm_artist_tokens(artists)
    return [row for row in rows if wanted and
            _norm_title_only(_strip_ost_subtitle(row.get("song_name") or "")) == wanted and
            (not credits or same_credit(credits, _norm_artist_tokens(row.get("singers") or "")))]


class MusicProxyApp:
    def __init__(self, index_cache: MusicIndexCache):
        self.index_cache = index_cache
        self.owntone = OwnToneClient()
        self.owntone_lock = asyncio.Lock()
        self.library_write_lock = asyncio.Lock()
        self.upgrade_job = _load_upgrade_job()
        self.upgrade_task: asyncio.Task | None = None
        self.client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(
                uds=UPSTREAM_SOCK,
                limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
            ),
            timeout=httpx.Timeout(180.0, connect=5.0),
            follow_redirects=False,
        )
        self.airplay_now_playing: dict[str, object] = {}
        self.airplay_control_gen: int = 0
        self._last_airplay_sig: tuple[Any, ...] | None = None
        self.virtual_resolved: dict[str, str] = {}
        self.virtual_pinned: dict[str, dict[str, Any]] = {}
        self.virtual_locks: dict[str, asyncio.Lock] = {}
        self._last_fnos_scan_at: float = 0.0
        self.virtual_lyrics: dict[str, str] = {}
        self.virtual_prewarms: dict[str, asyncio.Task] = {}
        self.virtual_imports: dict[str, asyncio.Task] = {}
        self._mobile_import_sem = asyncio.Semaphore(2)
        self._active_file_guids: set[str] = set()
        self._fav_tail = {}
        self._air_revision = time.time_ns() // 1000000
        self._air_changed = asyncio.Event()
        self._ws_ready = False
        self._bg_tasks: set[asyncio.Task] = set()

    def _enqueue_favorite(self, key, operation):
        previous = self._fav_tail.get(key)
        async def run():
            if previous is not None:
                await asyncio.gather(asyncio.shield(previous), return_exceptions=True)
            if self._fav_tail.get(key) is not asyncio.current_task():
                return 200, None, json.dumps({"code": 99999, "msg": "已被后续操作取代"}).encode()
            return await operation()
        task = self._track_bg_task(run(), label="favorite")
        self._fav_tail[key] = task
        def done(t):
            if self._fav_tail.get(key) is t:
                self._fav_tail.pop(key, None)
        task.add_done_callback(done)
        return task

    async def watch_outputs(self):
        import aiohttp
        backoff = 1
        while True:
            try:
                async with aiohttp.ClientSession() as client:
                    async with client.ws_connect("http://127.0.0.1:3688", protocols=["notify"], heartbeat=30) as ws:
                        await ws.send_json({"notify": ["player", "outputs", "volume", "queue"]})
                        self._ws_ready = True
                        backoff = 1
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                self._air_revision += 1
                                self._air_changed.set()
                                self._air_changed = asyncio.Event()
            except Exception:
                log.warning("OwnTone notifications unavailable, using periodic sync")
            finally:
                self._ws_ready = False
                self._air_changed.set()
                self._air_changed = asyncio.Event()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def storage_health(self):
        import sqlite3
        from contextlib import closing
        warnings = []
        roots = {"/", os.path.dirname(self.index_cache.db_path), DEFAULT_MUSIC_ROOT}
        try:
            with closing(sqlite3.connect(Path(self.index_cache.db_path).as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                db.execute("SELECT 1 FROM track LIMIT 1").fetchone()
                roots.update(row[0] for row in db.execute("SELECT path FROM shared_library") if row[0])
        except (sqlite3.Error, OSError, ValueError):
            warnings.append("曲库数据库暂不可读")
        for root in roots:
            try:
                fs = os.statvfs(root)
                if fs.f_flag & os.ST_RDONLY:
                    warnings.append("存储处于只读状态")
                if not fs.f_bavail:
                    warnings.append("存储空间已满")
            except OSError:
                warnings.append("曲库目录不可用")
        return list(dict.fromkeys(warnings))

    def _track_bg_task(self, coro, *, label: str = "") -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._bg_tasks.add(t)

        def _on_done(task: asyncio.Task) -> None:
            self._bg_tasks.discard(task)
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                log.warning("Background task %s failed: %s", label or "unnamed", exc)

        t.add_done_callback(_on_done)
        return t

    def _schedule_prewarm(self, vguid: str) -> None:
        if not vguid or not vguid.startswith("fnos-ch-"):
            return
        existing = self.virtual_prewarms.get(vguid)
        if existing and not existing.done():
            return
        for k, t in list(self.virtual_prewarms.items()):
            if t.done():
                self.virtual_prewarms.pop(k, None)
        if len(self.virtual_prewarms) >= 8:
            return

        async def _runner() -> None:
            try:
                try:
                    v_title, v_artist = self._virtual_track_meta(vguid)
                    local_hit = await asyncio.to_thread(
                        self._find_existing_local_track, v_title, v_artist, "", False
                    )
                    if local_hit and local_hit.get("path") and os.path.isfile(str(local_hit["path"])):
                        return
                except KeyError:
                    pass
                tid, _ = await self._resolve_virtual_track(vguid)
                await ensure_stream_started(tid, is_prewarm=True)
            except Exception:
                pass

        self.virtual_prewarms[vguid] = asyncio.create_task(_runner())

    def _prune_virtual_maps(self) -> None:
        if len(self.virtual_resolved) > 3000:
            for k in list(self.virtual_resolved.keys())[: len(self.virtual_resolved) - 2500]:
                self.virtual_resolved.pop(k, None)
        if len(self.virtual_locks) > 3000:
            for k, lk in list(self.virtual_locks.items()):
                if not lk.locked():
                    self.virtual_locks.pop(k, None)
                if len(self.virtual_locks) <= 2500:
                    break
        now = time.monotonic()
        for k, entry in list(self.virtual_pinned.items()):
            if (now - float(entry.get("ts") or 0)) > _VIRTUAL_PINNED_TTL_SEC:
                self.virtual_pinned.pop(k, None)
        while len(self.virtual_pinned) > _VIRTUAL_PINNED_MAX:
            self.virtual_pinned.pop(next(iter(self.virtual_pinned)), None)
        if len(self.virtual_lyrics) > _VIRTUAL_LYRICS_MAX:
            for k in list(self.virtual_lyrics.keys())[: len(self.virtual_lyrics) - 900]:
                self.virtual_lyrics.pop(k, None)

    def _get_valid_pinned(self, vguid: str) -> dict[str, Any] | None:
        pinned = self.virtual_pinned.pop(vguid, None)
        if not pinned:
            return None
        if (time.monotonic() - float(pinned.get("ts") or 0)) > _VIRTUAL_PINNED_TTL_SEC:
            return None
        self.virtual_pinned[vguid] = pinned
        return pinned

    async def _resolve_preview_track(
        self, vguid: str, force_refresh: bool = False, skip_kuwo: bool = False
    ) -> tuple[str, dict[str, Any]]:
        tid = vguid.removeprefix("fnos-preview-")
        if not force_refresh:
            item = get_cached_track(tid)
            if item:
                return tid, item
            mapped = self.virtual_resolved.get(vguid)
            if mapped:
                mitem = get_cached_track(mapped)
                if mitem:
                    return mapped, mitem
        meta = get_preview_meta(tid)
        if not meta:
            raise KeyError("试听已过期，请重新检索")
        lock = self.virtual_locks.setdefault(vguid, asyncio.Lock())
        async with lock:
            if force_refresh:
                old_mapped = self.virtual_resolved.pop(vguid, None)
                invalidate_cached_track(tid)
                if old_mapped:
                    invalidate_cached_track(old_mapped)
            else:
                mapped = self.virtual_resolved.get(vguid)
                if mapped:
                    mitem = get_cached_track(mapped)
                    if mitem:
                        return mapped, mitem
            title = meta.get("song_name", "")
            singers = meta.get("singers", "")
            first_ar = re.split(r"[/,&、;+]", singers)[0].strip()
            q = f"{title} {first_ar}".strip()
            res = await resolve_online_track_fast_async(q, title, singers, skip_kuwo=skip_kuwo)
            results = _matching_sources(res.get("results") or [], title, singers)
            if not results and (skip_kuwo or res.get("results")):
                res = await resolve_online_track_fast_async(q, title, singers, skip_kuwo=not skip_kuwo)
                results = _matching_sources(res.get("results") or [], title, singers)
            if not results:
                raise KeyError("试听音源暂不可用，请重新检索")
            best = results[0]
            self.virtual_resolved[vguid] = best["tid"]
            self._prune_virtual_maps()
            full = get_cached_track(best["tid"]) or best
            return best["tid"], full

    async def _airplay_local_uri(self, tr: dict[str, Any]) -> str:
        guid = str(tr.get("guid") or "")
        uri = await self.owntone.find_track_uri_by_path(tr["path"], tr["title"])
        if uri:
            return uri
        return f"http://{INTERNAL_HTTP_HOST}:{INTERNAL_HTTP_PORT}/music/api/ext/local-stream?guid={guid}"

    @staticmethod
    def _airplay_local_now_playing(tr: dict[str, Any], *, guid: str = "") -> dict[str, Any]:
        local_guid = str(tr.get("guid") or "")
        return {
            "mode": "local",
            "guid": guid or local_guid,
            "local_guid": local_guid,
            "title": tr.get("title", ""),
            "artist": tr.get("artist_str", ""),
            "album": tr.get("album", ""),
            "cover_url": f"/music/api/v1/static/cover/track?guid={local_guid}",
        }

    async def _resolve_airplay_local_for_virtual(
        self, vguid: str, hint_title: str = "", hint_artist: str = ""
    ) -> tuple[str, dict[str, Any]] | None:
        v_title = ""
        v_artist = ""
        try:
            v_title, v_artist = self._virtual_track_meta(vguid)
        except KeyError:
            v_title = str(hint_title or "").strip()
            v_artist = str(hint_artist or "").strip()
        if not v_title:
            return None
        local_hit = await asyncio.to_thread(
            self._find_existing_local_track, v_title, v_artist, "", False
        )
        if not local_hit or not local_hit.get("guid"):
            return None
        tr = self.index_cache.get_track_by_guid(str(local_hit["guid"])) or local_hit
        path = str(tr.get("path") or "")
        if not path or not os.path.isfile(path):
            return None
        uri = await self._airplay_local_uri(tr)
        return uri, self._airplay_local_now_playing(tr, guid=vguid)

    async def _resolve_virtual_track(
        self, vguid: str, force_refresh: bool = False, skip_kuwo: bool = False
    ) -> tuple[str, dict[str, Any]]:
        if vguid.startswith("fnos-preview-"):
            return await self._resolve_preview_track(vguid, force_refresh=force_refresh, skip_kuwo=skip_kuwo)
        if not force_refresh:
            pinned = self._get_valid_pinned(vguid)
            if pinned and pinned.get("tid") and pinned.get("item"):
                return str(pinned["tid"]), dict(pinned["item"])
        vt = get_virtual_track(vguid)
        if not vt:
            raise KeyError("线上曲目已过期，请刷新列表")
        lock = self.virtual_locks.setdefault(vguid, asyncio.Lock())
        async with lock:
            if force_refresh:
                old_tid = self.virtual_resolved.pop(vguid, None)
                if old_tid:
                    invalidate_cached_track(old_tid)
                self.virtual_pinned.pop(vguid, None)
            else:
                pinned = self._get_valid_pinned(vguid)
                if pinned and pinned.get("tid") and pinned.get("item"):
                    return str(pinned["tid"]), dict(pinned["item"])
                cached_tid = self.virtual_resolved.get(vguid)
                if cached_tid:
                    cached_item = get_cached_track(cached_tid)
                    if cached_item:
                        self.virtual_resolved.pop(vguid, None)
                        self.virtual_resolved[vguid] = cached_tid
                        return cached_tid, cached_item
            artist = re.split(r"[/,&、;+]", str(vt.get("artist") or ""))[0].strip()
            q = f"{vt.get('title', '')} {artist}".strip()
            res = await resolve_online_track_fast_async(
                q,
                vt.get("title", ""),
                vt.get("artist", ""),
                skip_kuwo=skip_kuwo,
            )
            results = _matching_sources(res.get("results") or [], vt.get("title", ""), vt.get("artist", ""))
            if not results and (skip_kuwo or res.get("results")):
                res = await resolve_online_track_fast_async(
                    q,
                    vt.get("title", ""),
                    vt.get("artist", ""),
                    skip_kuwo=not skip_kuwo,
                )
                results = _matching_sources(res.get("results") or [], vt.get("title", ""), vt.get("artist", ""))
            if not results:
                raise RuntimeError("暂未找到可用线上音源")
            best = results[0]
            self.virtual_resolved.pop(vguid, None)
            self.virtual_resolved[vguid] = best["tid"]
            self._prune_virtual_maps()
            full = get_cached_track(best["tid"]) or best
            return best["tid"], full

    async def _prepare_virtual_stream_with_retry(
        self, vguid: str, is_preview: bool
    ) -> tuple[str, Any, dict[str, Any]]:
        resolver = self._resolve_preview_track if is_preview else self._resolve_virtual_track
        tid, item = await resolver(vguid)
        try:
            state, meta = await ensure_stream_started(tid)
            return tid, state, meta
        except Exception as first_exc:
            was_kuwo = str((item or {}).get("source") or "") == "KuwoMusicClient"
            log.warning("Stream start failed for %s (tid=%s, err=%s); retrying fresh resolve", vguid, tid, first_exc)
            invalidate_cached_track(tid)
            tid2, _ = await resolver(vguid, force_refresh=True, skip_kuwo=was_kuwo)
            state2, meta2 = await ensure_stream_started(tid2)
            return tid2, state2, meta2

    async def _serve_online_stream(
        self,
        writer: asyncio.StreamWriter,
        m: str,
        tid: str,
        raw_headers: list[tuple[str, str]],
        is_dl: bool = False,
        prestarted: tuple[Any, dict[str, Any]] | None = None,
    ) -> None:
        body_headers_sent = False
        try:
            range_hdr = next((v.strip() for k, v in raw_headers if k.lower() == "range"), "")
            is_tiny_probe = (not is_dl and m == "GET" and range_hdr in ("bytes=0-1", "bytes=0-0"))
            if is_tiny_probe and prestarted is None:
                try:
                    probe = await probe_online_stream(tid)
                    p_ext = str(probe.get("ext") or "mp3").lower()
                    p_ctype = {
                        "flac": "audio/flac",
                        "mp3": "audio/mpeg",
                        "m4a": "audio/mp4",
                        "wav": "audio/wav",
                        "ogg": "audio/ogg",
                    }.get(p_ext, "application/octet-stream")
                    if probe.get("cached_path"):
                        c_path = str(probe["cached_path"])
                        c_sz = int(probe.get("total") or os.path.getsize(c_path))
                        await _serve_file_range(
                            writer,
                            c_path,
                            raw_headers,
                            p_ctype,
                            cache_control="private, max-age=86400",
                            etag=f'"{tid}-{c_sz}"',
                        )
                        return
                    fb = probe.get("first_bytes")
                    p_total = int(probe.get("total") or 0)
                    if fb and p_total > 0:
                        req_end = 0 if range_hdr == "bytes=0-0" else min(1, len(fb) - 1)
                        sliced = fb[: req_end + 1]
                        body_headers_sent = True
                        await _write_http_response(
                            writer,
                            206,
                            [
                                ("Content-Type", p_ctype),
                                ("Accept-Ranges", "bytes"),
                                ("Content-Range", f"bytes 0-{len(sliced) - 1}/{p_total}"),
                                ("Cross-Origin-Resource-Policy", "same-origin"),
                                ("Cache-Control", "private, max-age=86400"),
                                ("ETag", f'"{tid}-{p_total}"'),
                            ],
                            sliced,
                        )
                        return
                except Exception as exc:
                    log.debug("Probe fallback to stream start for tid=%s: %s", tid, exc)

            state, meta = prestarted if prestarted is not None else await ensure_stream_started(tid)
            ext = meta.get("ext", "mp3")
            ctype = {
                "flac": "audio/flac",
                "mp3": "audio/mpeg",
                "m4a": "audio/mp4",
                "wav": "audio/wav",
                "ogg": "audio/ogg",
            }.get(ext, "application/octet-stream")
            dl_hdrs: list[tuple[str, str]] = []
            if is_dl:
                dl_hdrs.append((
                    "Content-Disposition",
                    _build_download_disposition(str(meta.get("song_name") or ""), str(meta.get("singers") or ""), ext),
                ))
            if isinstance(state, str):
                f_sz = os.path.getsize(state) if os.path.isfile(state) else 0
                await _serve_file_range(
                    writer,
                    state,
                    raw_headers,
                    ctype,
                    extra_headers=dl_hdrs,
                    head_only=(m == "HEAD"),
                    cache_control="private, max-age=86400",
                    etag=(f'"{tid}-{f_sz}"' if f_sz > 0 else None),
                )
                return

            job = state
            if is_dl:
                job.keep_alive_download = True
            total = job.total_bytes
            if m == "HEAD":
                head_hdrs = [
                    ("Content-Type", ctype),
                    ("Accept-Ranges", "bytes"),
                    ("Cross-Origin-Resource-Policy", "same-origin"),
                    ("Cache-Control", "private, max-age=86400" if total else "no-store"),
                    *dl_hdrs,
                ]
                if total:
                    head_hdrs.append(("Content-Length", str(total)))
                    head_hdrs.append(("ETag", f'"{tid}-{total}"'))
                await _write_http_response(
                    writer,
                    200,
                    head_hdrs,
                    b"",
                )
                return

            if not total:
                if not is_dl and m == "GET" and not range_hdr:
                    fh = None
                    for cand in (job.tmp_path, job.out_path):
                        try:
                            fh = await asyncio.to_thread(open, cand, "rb")
                            break
                        except FileNotFoundError:
                            continue
                    if fh is None:
                        raise FileNotFoundError("stream file disappeared")
                    job.acquire_reader()
                    try:
                        hdr_lines = [
                            b"HTTP/1.1 200 OK\r\n",
                            _encode_header_line("Content-Type", ctype),
                            b"Accept-Ranges: none\r\n",
                            b"Cross-Origin-Resource-Policy: same-origin\r\n",
                            b"Cache-Control: no-store\r\n",
                            b"Transfer-Encoding: chunked\r\n",
                            b"Connection: close\r\n\r\n",
                        ]
                        body_headers_sent = True
                        writer.write(b"".join(hdr_lines))
                        await writer.drain()
                        pos = 0
                        aborted_mid_stream = False
                        while True:
                            async with job.cond:
                                while not job.done and job.written_bytes <= pos:
                                    await job.cond.wait()
                            if job.error and job.written_bytes <= pos and not os.path.isfile(job.out_path):
                                aborted_mid_stream = True
                                break
                            chunk = await asyncio.to_thread(fh.read, 262144)
                            if not chunk:
                                if job.done:
                                    break
                                continue
                            writer.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                            await writer.drain()
                            pos += len(chunk)
                        if not aborted_mid_stream:
                            writer.write(b"0\r\n\r\n")
                            await writer.drain()
                        else:
                            transport = writer.transport
                            if transport is not None:
                                transport.abort()
                    finally:
                        job.release_reader()
                        await asyncio.to_thread(fh.close)
                    return
                full_path = await job.wait_done()
                f_sz = os.path.getsize(full_path) if os.path.isfile(full_path) else 0
                await _serve_file_range(
                    writer,
                    full_path,
                    raw_headers,
                    ctype,
                    extra_headers=dl_hdrs,
                    head_only=False,
                    cache_control="private, max-age=86400",
                    etag=(f'"{tid}-{f_sz}"' if f_sz > 0 else None),
                )
                return

            status, start, end, invalid = _parse_byte_range(raw_headers, total)
            if invalid:
                await _write_http_response(writer, 416, [("Content-Range", f"bytes */{total}")], b"")
                return

            # Tail range seeks beyond buffered bytes pass through upstream 206 directly
            if start > max(512 * 1024, job.written_bytes + 4 * 1024 * 1024) and not job.done:
                proxied = False
                headers_sent = False
                try:
                    up_headers = {
                        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                        **(job.item.get("_headers") or {}),
                        "Range": f"bytes={start}-{end}",
                    }
                    up_client = _get_stream_http_client()
                    async with up_client.stream(
                        "GET",
                        job.item["_url"],
                        headers=up_headers,
                        cookies=job.item.get("_cookies") or None,
                    ) as up_resp:
                        if up_resp.status_code == 206:
                            proxied = True
                            up_len = max(0, end - start + 1)
                            up_cl = up_resp.headers.get("content-length")
                            if up_cl and up_cl.isdigit():
                                up_len = int(up_cl)
                            up_cr = up_resp.headers.get("content-range") or f"bytes {start}-{end}/{total}"
                            hdr_lines = [
                                b"HTTP/1.1 206 Partial Content\r\n",
                                _encode_header_line("Content-Type", ctype),
                                b"Accept-Ranges: bytes\r\n",
                                _encode_header_line("Content-Range", up_cr),
                                _encode_header_line("Content-Length", str(up_len)),
                                *[_encode_header_line(dk, dv) for dk, dv in dl_hdrs],
                                b"Cross-Origin-Resource-Policy: same-origin\r\n",
                                b"Cache-Control: private, max-age=86400\r\n",
                                _encode_header_line("ETag", f'"{tid}-{total}"'),
                                b"Connection: close\r\n\r\n",
                            ]
                            headers_sent = True
                            writer.write(b"".join(hdr_lines))
                            await writer.drain()
                            async for chunk in up_resp.aiter_bytes(131072):
                                if chunk:
                                    writer.write(chunk)
                                    await writer.drain()
                except Exception:
                    if headers_sent:
                        return
                    proxied = False
                if proxied:
                    return
                full_path = await job.wait_done()
                f_sz = os.path.getsize(full_path) if os.path.isfile(full_path) else 0
                await _serve_file_range(
                    writer,
                    full_path,
                    raw_headers,
                    ctype,
                    extra_headers=dl_hdrs,
                    cache_control="private, max-age=86400",
                    etag=(f'"{tid}-{f_sz}"' if f_sz > 0 else None),
                )
                return

            fh = None
            for cand in (job.tmp_path, job.out_path):
                try:
                    fh = await asyncio.to_thread(open, cand, "rb")
                    break
                except FileNotFoundError:
                    continue
            if fh is None:
                raise FileNotFoundError("stream file disappeared")

            job.acquire_reader()
            aborted_mid_stream = False
            try:
                length = max(0, end - start + 1)
                hdrs = [
                    ("Content-Type", ctype),
                    ("Accept-Ranges", "bytes"),
                    ("Cross-Origin-Resource-Policy", "same-origin"),
                    ("Cache-Control", "private, max-age=86400"),
                    ("ETag", f'"{tid}-{total}"'),
                    *dl_hdrs,
                ]
                if status == 206:
                    hdrs.append(("Content-Range", f"bytes {start}-{end}/{total}"))
                hdrs.append(("Content-Length", str(length)))
                hdrs.append(("Connection", "close"))
                reason = "Partial Content" if status == 206 else "OK"
                head = [f"HTTP/1.1 {status} {reason}\r\n".encode("latin1")]
                for hk, hv in hdrs:
                    head.append(_encode_header_line(hk, hv))
                head.append(b"\r\n")
                body_headers_sent = True
                writer.write(b"".join(head))
                await writer.drain()

                pos = start
                remaining = length
                if pos > 0:
                    await asyncio.to_thread(fh.seek, pos)
                while remaining > 0:
                    async with job.cond:
                        while not job.done and job.written_bytes <= pos:
                            await job.cond.wait()
                    if job.error and job.written_bytes <= pos and not os.path.isfile(job.out_path):
                        log.warning("Stream job aborted mid-transfer for tid=%s: %s", tid, job.error)
                        aborted_mid_stream = True
                        break
                    chunk = await asyncio.to_thread(fh.read, min(262144, remaining))
                    if not chunk:
                        if job.done:
                            break
                        continue
                    writer.write(chunk)
                    await writer.drain()
                    pos += len(chunk)
                    remaining -= len(chunk)
            finally:
                job.release_reader()
                await asyncio.to_thread(fh.close)
                if aborted_mid_stream:
                    transport = writer.transport
                    if transport is not None:
                        transport.abort()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            if body_headers_sent:
                log.warning("Online stream error after headers sent (tid=%s): %s", tid, exc)
                return
            await _write_json_response(writer, 404, {"ok": False, "error": str(exc)})
        return


    async def _fetch_virtual_lyric(self, guid: str) -> str:
        cached_lrc = self.virtual_lyrics.pop(guid, None)
        if cached_lrc is not None:
            self.virtual_lyrics[guid] = cached_lrc
            return cached_lrc
        raw = ""
        if guid.startswith("fnos-ch-"):
            vt = get_virtual_track(guid)
            if vt:
                pinned_item = (self._get_valid_pinned(guid) or {}).get("item")
                if pinned_item:
                    raw = str(pinned_item.get("_lyric") or "")
                if not raw and vt.get("netease_id"):
                    raw = await fetch_netease_lyric(vt["netease_id"])
                if not raw:
                    tid = self.virtual_resolved.get(guid)
                    if tid:
                        raw = str((get_cached_track(tid) or {}).get("_lyric") or "")
                if not raw:
                    try:
                        intl = await fetch_official_metadata(vt.get("title", ""), vt.get("artist", ""))
                        raw = str(((intl.get("lrclib") or {}).get("synced_lyrics")) or "")
                    except Exception:
                        raw = ""
        elif guid.startswith("fnos-preview-"):
            tid = guid.removeprefix("fnos-preview-")
            item = get_cached_track(tid) or get_preview_meta(tid)
            if item:
                raw = str(item.get("_lyric") or "")
                if not raw:
                    try:
                        intl = await fetch_official_metadata(item.get("song_name", ""), item.get("singers", ""))
                        raw = str(((intl.get("lrclib") or {}).get("synced_lyrics")) or "")
                    except Exception:
                        raw = ""
        cleaned, _ = strip_lyric_ads(raw)
        final_lrc = cleaned.strip() or raw.strip()
        if final_lrc:
            self.virtual_lyrics.pop(guid, None)
            self.virtual_lyrics[guid] = final_lrc
            if len(self.virtual_lyrics) > _VIRTUAL_LYRICS_MAX:
                for k in list(self.virtual_lyrics.keys())[: len(self.virtual_lyrics) - 900]:
                    self.virtual_lyrics.pop(k, None)
        return final_lrc

    def _default_download_root(self) -> str:
        libs = self.index_cache.get_libraries()
        roots = [str(l.get("path") or "").strip() for l in libs if l.get("path")]
        return roots[0] if roots else DEFAULT_MUSIC_ROOT

    def _existing_tracks_map(self) -> dict[str, dict[str, Any]]:
        idx_data = self.index_cache.get()
        return {
            _norm_match_key(t.get("title", ""), t.get("artist_str", "")): {
                "guid": t.get("guid", ""),
                "cover_guid": t.get("cover_guid", ""),
                "suffix": t.get("suffix", ""),
                "size": int(t.get("size") or 0),
                "is_favorite": bool(t.get("is_favorite")),
                "artist_str": t.get("artist_str", ""),
                "title": t.get("title", ""),
            }
            for t in idx_data.get("tracks_list", [])
        }

    def _virtual_track_meta(self, vguid: str) -> tuple[str, str]:
        if vguid.startswith("fnos-ch-"):
            vt = get_virtual_track(vguid)
            if not vt:
                raise KeyError("线上曲目已过期，请刷新列表")
            return str(vt.get("title") or ""), str(vt.get("artist") or "")
        if vguid.startswith("fnos-preview-"):
            tid = vguid.removeprefix("fnos-preview-")
            item = get_cached_track(tid) or get_cached_track(self.virtual_resolved.get(vguid) or "")
            if item:
                return str(item.get("song_name") or ""), str(item.get("singers") or "")
            meta = get_preview_meta(tid)
            if meta:
                return str(meta.get("song_name") or ""), str(meta.get("singers") or "")
            raise KeyError("线上曲目缓存已过期，请重新搜索")
        raise KeyError("不支持的线上曲目 ID")

    @staticmethod
    def _norm_artist_set(artist_str: str) -> set[str]:
        out: set[str] = set()
        for part in re.split(r"[/,&、;+]|\s+feat\.?\s+|\s+ft\.?\s+", artist_str or "", flags=re.I):
            tok = _norm_match_key("", part).lstrip("|")
            if tok:
                out.add(tok)
        return out

    @staticmethod
    def _artist_tokens_match(want_set: set[str], have_set: set[str]) -> bool:
        return same_credit(want_set, have_set)

    def _find_existing_local_track(
        self, title: str, artist: str, audio_path: str = "", force_refresh: bool = False
    ) -> dict[str, Any] | None:
        if force_refresh:
            self.index_cache.get(force=True)
        if audio_path:
            by_path = self.index_cache.get_track_by_path(audio_path)
            return by_path
        idx_data = self.index_cache.get()
        tracks_list = idx_data.get("tracks_list", [])
        target_key = _norm_match_key(title, artist)
        if not _norm_title_only(title):
            return None
        if target_key:
            for t in tracks_list:
                if _norm_match_key(t.get("title", ""), t.get("artist_str", "")) == target_key:
                    return t
        title_key = _norm_match_key(title, "")
        ost_title_key = _norm_title_only(_strip_ost_subtitle(title))
        want_artists = self._norm_artist_set(artist)
        if title_key and want_artists:
            for t in tracks_list:
                t_raw = t.get("title", "")
                t_key = _norm_match_key(t_raw, "")
                t_ost = _norm_title_only(_strip_ost_subtitle(t_raw))
                if t_key == title_key or (ost_title_key and t_ost == ost_title_key):
                    have_artists = self._norm_artist_set(str(t.get("artist_str") or ""))
                    if self._artist_tokens_match(want_artists, have_artists):
                        return t
        # Non-derivative base-title fallback (matches OST parentheticals like '归期(动画《...》插曲)' without matching Live/Remix/Cover)
        deriv_pat = re.compile(r"\b(live|remix|dj|karaoke|instrumental)\b|伴奏|现场|翻唱|重录", re.I)
        def _strip_non_deriv_notes(s: str) -> str:
            s = re.sub(r"\s+-+\s+(?:电影|电视|电视剧|动画|动漫|游戏).*$", "", s or "")
            return re.sub(r"\s*[\(（\[【][^\)）\]】]*[\)）\]】]", "", s).strip()
        if not deriv_pat.search(title or "") and want_artists:
            want_base = _norm_match_key(_strip_non_deriv_notes(title or ""), "")
            if want_base and want_base != "|":
                for t in tracks_list:
                    lt = str(t.get("title") or "")
                    if deriv_pat.search(lt):
                        continue
                    have_base = _norm_match_key(_strip_non_deriv_notes(lt), "")
                    if have_base == want_base:
                        have_artists = self._norm_artist_set(str(t.get("artist_str") or ""))
                        if self._artist_tokens_match(want_artists, have_artists):
                            return t
        return None

    async def _safe_fetch_virtual_lyric(self, vguid: str, timeout: float = 4.0) -> str:
        try:
            return await asyncio.wait_for(self._fetch_virtual_lyric(vguid), timeout=timeout)
        except Exception:
            return ""

    async def _wait_and_rescan_published_track(
        self,
        res_title: str,
        res_artist: str,
        audio_path: str,
        raw_headers: list[tuple[str, str]],
        *,
        rescan_wait_steps: int = 40,
    ) -> tuple[dict[str, Any] | None, dict[str, object]]:
        """Wait briefly for trim.music inotify indexing, fall back to rescan (handling debounce), and poll until indexed."""
        indexed_track: dict[str, Any] | None = None
        for _ in range(4):
            await asyncio.sleep(0.5)
            indexed_track = await asyncio.to_thread(
                self._find_existing_local_track, res_title, res_artist, audio_path, True
            )
            if indexed_track and indexed_track.get("guid"):
                break

        if indexed_track and indexed_track.get("guid"):
            try:
                owntone_ok = await self.owntone.trigger_rescan()
            except Exception:
                owntone_ok = False
            return indexed_track, {"ok": owntone_ok, "fnos": True, "owntone": owntone_ok, "via": "inotify"}

        scan_res = await self.trigger_library_rescan(raw_headers)
        if scan_res.get("debounced"):
            for _ in range(8):
                await asyncio.sleep(0.5)
                indexed_track = await asyncio.to_thread(
                    self._find_existing_local_track, res_title, res_artist, audio_path, True
                )
                if indexed_track and indexed_track.get("guid"):
                    owntone_ok = bool(scan_res.get("owntone"))
                    if not owntone_ok:
                        try:
                            owntone_ok = await self.owntone.trigger_rescan()
                        except Exception:
                            owntone_ok = False
                    return indexed_track, {"ok": owntone_ok, "fnos": True, "owntone": owntone_ok, "via": "inotify-after-debounce"}
            scan_res = await self.trigger_library_rescan(raw_headers, force=True)

        if audio_path or scan_res.get("fnos") or scan_res.get("ok"):
            for _ in range(rescan_wait_steps):
                await asyncio.sleep(0.5)
                indexed_track = await asyncio.to_thread(
                    self._find_existing_local_track, res_title, res_artist, audio_path, True
                )
                if indexed_track and indexed_track.get("guid"):
                    break
        return indexed_track, scan_res

    @staticmethod
    def _is_tiny_range_probe(raw_headers: list[tuple[str, str]]) -> bool:
        range_hdr = next((v.strip() for k, v in raw_headers if k.lower() == "range"), "")
        if not range_hdr:
            return False
        m = re.fullmatch(r"bytes\s*=\s*0\s*-\s*(\d+)", range_hdr, flags=re.I)
        return bool(m and int(m.group(1)) <= 1024)

    def _schedule_mobile_download_import(
        self,
        v_guid: str,
        raw_headers: list[tuple[str, str]],
        user: dict[str, Any] | None,
    ) -> None:
        """Asynchronously publish a mobile-downloaded virtual track into the NAS library and rescan."""
        if not user or user.get("role") != "admin":
            return
        existing_task = self.virtual_imports.get(v_guid)
        if existing_task and not existing_task.done():
            return
        for k, t in list(self.virtual_imports.items()):
            if t.done():
                self.virtual_imports.pop(k, None)
        saved_headers = list(raw_headers)

        async def _importer() -> None:
            try:
                async with self._mobile_import_sem:
                    log.info("MOBILE_DL_IMPORT_START vguid=%s", v_guid)
                    res = await self._ensure_virtual_track_downloaded(v_guid, saved_headers)
                    log.info(
                        "MOBILE_DL_IMPORT_DONE vguid=%s already=%s indexed=%s guid=%s path=%s via=%s",
                        v_guid,
                        bool(res.get("already_in_library")),
                        bool(res.get("indexed")),
                        res.get("guid") or "-",
                        res.get("audio_path") or "-",
                        ((res.get("scan") or {}).get("via") if isinstance(res.get("scan"), dict) else None) or "rescan",
                    )
            except Exception as exc:
                log.warning("MOBILE_DL_IMPORT_FAIL vguid=%s err=%s", v_guid, exc)
            finally:
                if self.virtual_imports.get(v_guid) is asyncio.current_task():
                    self.virtual_imports.pop(v_guid, None)

        task = self._track_bg_task(_importer(), label=f"mobile-dl-import:{v_guid}")
        self.virtual_imports[v_guid] = task

    async def _handle_virtual_head_probe(
        self,
        writer: asyncio.StreamWriter,
        v_guid: str,
        is_download_req: bool,
        *,
        is_preview: bool,
    ) -> None:
        """Serve lightweight HEAD probes for both fnos-ch-* and fnos-preview-* without starting full downloads."""
        try:
            tid, item = await asyncio.wait_for(
                self._resolve_virtual_track(v_guid),
                timeout=6.0,
            )
            probe = await asyncio.wait_for(probe_online_stream(tid), timeout=4.0)
            p_total = int(probe.get("total") or 0)
            p_ext = str(probe.get("ext") or (item or {}).get("ext") or "mp3").lower()
            p_ctype = {
                "flac": "audio/flac",
                "mp3": "audio/mpeg",
                "m4a": "audio/mp4",
                "wav": "audio/wav",
                "ogg": "audio/ogg",
            }.get(p_ext, "application/octet-stream")
            if p_total > 0:
                h_hdrs = [
                    ("Content-Type", p_ctype),
                    ("Accept-Ranges", "bytes"),
                    ("Content-Length", str(p_total)),
                    ("Cross-Origin-Resource-Policy", "same-origin"),
                    ("Cache-Control", "private, max-age=86400"),
                    ("ETag", f'"{tid}-{p_total}"'),
                ]
                if is_download_req:
                    h_hdrs.append((
                        "Content-Disposition",
                        _build_download_disposition(
                            str((item or {}).get("song_name") or ""),
                            str((item or {}).get("singers") or ""),
                            p_ext,
                        ),
                    ))
                await _write_http_response(writer, 200, h_hdrs, b"")
                return
        except Exception:
            pass
        if not is_preview:
            self._schedule_prewarm(v_guid)
        await _write_http_response(
            writer,
            503,
            [
                ("Retry-After", "2"),
                ("Cache-Control", "no-store"),
            ],
            b"",
        )

    async def _ensure_virtual_track_downloaded(
        self,
        vguid: str,
        raw_headers: list[tuple[str, str]],
        target_dir: str = "",
        new_subdir: str = "",
        custom_name: str = "",
    ) -> dict[str, Any]:
        """Ensure an online virtual track (fnos-ch-* / fnos-preview-*) is downloaded and indexed locally."""
        self._prune_virtual_maps()
        dl_lock = self.virtual_locks.setdefault(f"dl:{vguid}", asyncio.Lock())
        async with dl_lock:
            title, artist = self._virtual_track_meta(vguid)
            existing = await asyncio.to_thread(self._find_existing_local_track, title, artist, "", True)
            if existing and existing.get("guid"):
                return {
                    "ok": True,
                    "guid": existing["guid"],
                    "audio_path": existing.get("path", ""),
                    "dir": os.path.dirname(existing.get("path", "")) if existing.get("path") else "",
                    "size": int(existing.get("size") or 0),
                    "title": existing.get("title") or title,
                    "artist": existing.get("artist_str") or artist,
                    "indexed": True,
                    "already_in_library": True,
                }

            tid, _meta = await self._resolve_virtual_track(vguid)
            dest_root = (target_dir or "").strip() or self._default_download_root()
            ensure_music_dir(dest_root, new_subdir)
            lyric_override = await self._safe_fetch_virtual_lyric(vguid)
            staged = await stage_online_download(tid, lyric_override=lyric_override)
            async with self.library_write_lock:
                res = await publish_staged_download(staged, dest_root, new_subdir, custom_name)

            audio_path = str(res.get("audio_path") or "")
            res_title = str(res.get("title") or title)
            res_artist = str(res.get("artist") or artist)
            indexed_track, scan_res = await self._wait_and_rescan_published_track(
                res_title, res_artist, audio_path, raw_headers, rescan_wait_steps=40
            )

            return {
                **res,
                "scan": scan_res,
                "guid": (indexed_track or {}).get("guid", ""),
                "indexed": bool(indexed_track and indexed_track.get("guid")),
                "already_in_library": False,
            }

    async def _ensure_virtual_tracks_batch(
        self,
        vguids: list[str],
        raw_headers: list[tuple[str, str]],
    ) -> dict[str, str]:
        """Concurrently download/stage multiple virtual tracks, publish under one lock, and rescan once."""
        unique_vguids = list(dict.fromkeys(g for g in vguids if g.startswith(("fnos-ch-", "fnos-preview-"))))
        resolved_guids: dict[str, str] = {}
        if not unique_vguids:
            return resolved_guids

        await asyncio.to_thread(self.index_cache.get, force=True)
        pending: list[tuple[str, str, str]] = []
        for vg in unique_vguids:
            title, artist = self._virtual_track_meta(vg)
            hit = self._find_existing_local_track(title, artist, "", False)
            if hit and hit.get("guid"):
                resolved_guids[vg] = str(hit["guid"])
            else:
                pending.append((vg, title, artist))

        if not pending:
            return resolved_guids

        dest_root = self._default_download_root()
        ensure_music_dir(dest_root, "")
        sem = asyncio.Semaphore(3)

        async def _prepare(vg: str, title: str, artist: str) -> tuple[str, str, str, dict[str, Any]]:
            async with sem:
                tid, _ = await self._resolve_virtual_track(vg)
                lyric_override = await self._safe_fetch_virtual_lyric(vg)
                staged = await stage_online_download(tid, lyric_override=lyric_override)
                return vg, title, artist, staged

        prepared = await asyncio.gather(*(_prepare(vg, t, a) for vg, t, a in pending))

        wait_targets: list[tuple[str, str, str, str]] = []
        async with self.library_write_lock:
            for vg, title, artist, staged in prepared:
                hit = await asyncio.to_thread(self._find_existing_local_track, title, artist, "", False)
                if hit and hit.get("guid"):
                    resolved_guids[vg] = str(hit["guid"])
                    continue
                pub = await publish_staged_download(staged, dest_root, "", "")
                wait_targets.append((vg, str(pub.get("title") or title), str(pub.get("artist") or artist), str(pub.get("audio_path") or "")))
        if wait_targets:
            remaining = list(wait_targets)
            triggered_full_scan = False
            next_scan_step = 4
            for step_idx in range(50):
                await asyncio.sleep(0.5)
                await asyncio.to_thread(self.index_cache.get, force=True)
                still_left = []
                for vg, rt, ra, ap in remaining:
                    hit = self._find_existing_local_track(rt, ra, ap, False)
                    if hit and hit.get("guid"):
                        resolved_guids[vg] = str(hit["guid"])
                    else:
                        still_left.append((vg, rt, ra, ap))
                remaining = still_left
                if not remaining:
                    break
                if step_idx >= next_scan_step and not triggered_full_scan:
                    force_scan = next_scan_step > 4
                    scan_res = await self.trigger_library_rescan(raw_headers, force=force_scan)
                    if scan_res.get("debounced"):
                        next_scan_step = step_idx + 8
                    else:
                        triggered_full_scan = True
            if not triggered_full_scan:
                try:
                    await self.owntone.trigger_rescan()
                except Exception:
                    pass

        for vg, _, _, _ in pending:
            if vg not in resolved_guids:
                raise RuntimeError("部分歌曲已无损下载到 NAS，曲库正在建立索引，请稍后重试")
        return resolved_guids

    def _resolve_artists_and_album_v1(
        self,
        artist_str: str,
        album_name: str,
        cover_id: str,
        local_hit: dict[str, Any] | None = None,
        artists_meta: list[dict[str, Any]] | None = None,
        album_id: str = "",
        album_prefix: str = "",
    ) -> tuple[list[dict[str, str]], dict[str, Any]]:
        idx_data = self.index_cache.get()
        artists_by_name = idx_data.get("artists_by_name") or {}
        albums_by_key = idx_data.get("albums_by_key") or {}

        def _find_local_ar(name: str) -> dict[str, Any] | None:
            cf = name.casefold()
            hit = artists_by_name.get(cf)
            if hit:
                return hit
            norm = _norm_title_only(name)
            if norm:
                for k, v in artists_by_name.items():
                    if _norm_title_only(k) == norm:
                        return v
            return None

        resolved_artists: list[dict[str, str]] = []
        if local_hit and local_hit.get("artist_objs"):
            for a in local_hit["artist_objs"]:
                nm = str(a.get("name") or "").strip()
                if not nm:
                    continue
                ag = str(a.get("guid") or "").strip()
                if not ag:
                    local_ar = _find_local_ar(nm)
                    ag = str((local_ar or {}).get("guid") or "") or register_online_artist_name(nm)
                resolved_artists.append({"guid": ag, "name": nm})

        if not resolved_artists and artists_meta:
            for a in artists_meta:
                nm = str(a.get("name") or "").strip()
                if not nm:
                    continue
                local_ar = _find_local_ar(nm)
                if local_ar and local_ar.get("guid"):
                    ag = str(local_ar["guid"])
                elif str(a.get("id") or "").isdigit():
                    ag = f"fnos-oa-{a['id']}"
                else:
                    ag = register_online_artist_name(nm)
                resolved_artists.append({"guid": ag, "name": nm})

        if not resolved_artists:
            parts = [p.strip() for p in re.split(r"\s*/\s*|、|\s*;\s*", str(artist_str or "")) if p.strip()]
            if not parts:
                parts = ["未知歌手"]
            for nm in parts:
                local_ar = _find_local_ar(nm)
                if local_ar and local_ar.get("guid"):
                    ag = str(local_ar["guid"])
                elif nm == "未知歌手":
                    ag = ""
                else:
                    ag = register_online_artist_name(nm)
                resolved_artists.append({"guid": ag, "name": nm} if ag else {"name": nm})

        raw_album = re.sub(r"^在线\s*·\s*", "", str(album_name or "")).strip()
        primary_artist = resolved_artists[0]["name"] if resolved_artists else ""
        if primary_artist == "未知歌手":
            primary_artist = ""

        album_guid = ""
        album_cover = cover_id
        if local_hit and local_hit.get("album_guid"):
            album_guid = str(local_hit["album_guid"])
            if not raw_album:
                raw_album = str(local_hit.get("album") or "").strip()
            if local_hit.get("cover_guid"):
                album_cover = str(local_hit["cover_guid"])
        elif raw_album:
            al_cf = raw_album.casefold()
            ar_cf = primary_artist.casefold()
            local_al = albums_by_key.get((al_cf, ar_cf))
            if not local_al and not ar_cf and not str(album_id or "").isdigit():
                local_al = albums_by_key.get((al_cf, ""))
            if local_al and local_al.get("guid"):
                album_guid = str(local_al["guid"])
            elif str(album_id or "").isdigit():
                album_guid = f"fnos-oal-{album_id}"
            else:
                album_guid = register_online_album_query(raw_album, primary_artist)

        display_album = raw_album
        if album_prefix and display_album and not display_album.startswith(album_prefix):
            display_album = f"{album_prefix}{display_album}"
        elif album_prefix and not display_album:
            display_album = album_prefix.rstrip(" ·")

        album_obj: dict[str, Any] = {
            "name": display_album,
            "coverId": album_cover,
            "artists": resolved_artists,
        }
        if album_guid:
            album_obj["guid"] = album_guid
        return resolved_artists, album_obj

    def _channel_track_to_v1(self, t: dict[str, Any], album_prefix: str = "", sort_idx: int | None = None) -> dict[str, Any]:
        vguid = str(t.get("vguid") or "")
        hex_part = vguid.removeprefix("fnos-ch-")
        local_guid = str(t.get("local_guid") or "")
        local_hit = self.index_cache.get_track_by_guid(local_guid) if local_guid else None
        cover_id = (local_hit or {}).get("cover_guid") or f"fnos_ch_{hex_part}"
        artists, album_obj = self._resolve_artists_and_album_v1(
            artist_str=str(t.get("artist") or ""),
            album_name=str(t.get("album") or ""),
            cover_id=cover_id,
            local_hit=local_hit,
            artists_meta=t.get("artists_meta"),
            album_id=str(t.get("album_id") or ""),
            album_prefix=album_prefix,
        )
        now_ts = int(time.time())
        rank_no = int(sort_idx if sort_idx is not None else (t.get("rank") or 1))
        in_lib = bool(t.get("in_library"))
        local_suffix = str(t.get("local_suffix") or "").lower()
        fmt = local_suffix or "flac"
        local_size = int(t.get("local_size") or 0) if in_lib else 0
        return {
            "guid": vguid,
            "title": t.get("title") or "",
            "duration": int(t.get("duration_ms") or 0),
            "trackNo": rank_no,
            "sort": rank_no,
            "discNo": 1,
            "year": None,
            "coverId": cover_id,
            "artists": artists,
            "album": album_obj,
            "audioSpec": {"path": f"{t.get('title') or 'track'}.{fmt}", "format": fmt, "size": local_size, "bitrate": 960000, "sampleRate": 44100, "bitDepth": 16, "channels": 2, "codec": fmt},
            "hasLyric": True,
            "isFavorite": bool(t.get("local_is_favorite")),
            "inLibrary": in_lib,
            "localGuid": local_guid,
            "accessStatus": 0,
            "isCue": False,
            "createdAt": now_ts,
            "updatedAt": now_ts,
        }

    def _online_search_item_to_v1(
        self, it: dict[str, Any], rank: int, existing_map: dict[str, dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        tid = str(it.get("tid") or "")
        vguid = f"fnos-preview-{tid}"
        ext = str(it.get("ext") or "flac").lower()
        now_ts = int(time.time())
        hit = (existing_map or {}).get(_norm_match_key(it.get("song_name", ""), it.get("singers", "")))
        if hit is None:
            hit = self._find_existing_local_track(it.get("song_name", ""), it.get("singers", ""), "", False)
        local_guid = str((hit or {}).get("guid") or "")
        local_hit = self.index_cache.get_track_by_guid(local_guid) if local_guid else None
        cover_id = (local_hit or {}).get("cover_guid") or f"fnos_pv_{tid}"
        artists, album_obj = self._resolve_artists_and_album_v1(
            artist_str=str(it.get("singers") or ""),
            album_name=str(it.get("album") or ""),
            cover_id=cover_id,
            local_hit=local_hit,
            album_prefix="在线 · ",
        )
        if not album_obj.get("name"):
            album_obj["name"] = "在线音源"
        return {
            "guid": vguid,
            "title": it.get("song_name") or "",
            "duration": int(it.get("duration_s") or 0) * 1000,
            "trackNo": rank,
            "sort": rank,
            "discNo": 1,
            "year": None,
            "coverId": cover_id,
            "artists": artists,
            "album": album_obj,
            "audioSpec": {"path": f"{it.get('song_name') or 'track'}.{ext}", "format": ext, "size": int((hit or {}).get("size") or it.get("size_bytes") or 0), "bitrate": 960000 if it.get("is_lossless") else 320000, "sampleRate": 44100, "bitDepth": 16, "channels": 2, "codec": ext},
            "hasLyric": True,
            "isFavorite": bool((hit or {}).get("is_favorite")),
            "inLibrary": hit is not None,
            "localGuid": local_guid,
            "accessStatus": 0,
            "isCue": False,
            "createdAt": now_ts,
            "updatedAt": now_ts,
        }

    async def _search_online_cached(
        self, query_text: str, timeout_s: float = 2.5, settle_s: float = 0.55, *, fast: bool = True
    ) -> list[dict[str, Any]]:
        q = (query_text or "").strip()
        if not q:
            return []
        cache = getattr(self, "_v1_search_cache", None)
        if cache is None:
            cache = {}
            self._v1_search_cache = cache
        inflight = getattr(self, "_v1_search_inflight", None)
        if inflight is None:
            inflight = {}
            self._v1_search_inflight = inflight
        mode = "fast" if fast else "full"
        key = f"{mode}:{q.lower()}"
        now = time.monotonic()
        hit = cache.get(key)
        if hit and now - hit[0] < 120.0:
            return hit[1]
        existing_task = inflight.get(key)
        if existing_task is not None and not existing_task.done():
            try:
                return await asyncio.wait_for(asyncio.shield(existing_task), timeout=timeout_s + 0.5)
            except Exception:
                return []

        async def _run() -> list[dict[str, Any]]:
            try:
                if fast:
                    res = await asyncio.to_thread(search_online_fast, q, timeout_s, 15, True)
                else:
                    res = await asyncio.to_thread(
                        search_online, q, None, timeout_s, False, "", "", settle_after_match=settle_s, accept_other_matches=True
                    )
                errs = (res or {}).get("errors") or []
                items = list((res or {}).get("results") or [])
                if errs:
                    log.warning("ONLINE_SEARCH_%s q=%r got=%d errs=%s", mode.upper(), q, len(items), errs)
                if items:
                    cache[key] = (time.monotonic(), items)
                    if len(cache) > 64:
                        oldest = min(cache.items(), key=lambda kv: kv[1][0])[0]
                        cache.pop(oldest, None)
                return items
            except Exception as exc:
                log.warning("ONLINE_SEARCH_%s q=%r failed: %s", mode.upper(), q, exc)
                return []
            finally:
                inflight.pop(key, None)

        task = asyncio.create_task(_run())
        inflight[key] = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s + 0.5)
        except Exception:
            return []

    @staticmethod
    def _matching_virtual_playlists(q_kw: str, limit: int = 8) -> list[dict[str, Any]]:
        ql = (q_kw or "").strip().lower()
        if not ql:
            return []
        now_ts = int(time.time())
        matched: list[dict[str, Any]] = []
        for pl in VIRTUAL_PLAYLISTS.values():
            if ql in pl["name"].lower() or ql in pl["source"].lower() or ql in ("在线", "榜单", "热歌", "网易", "apple"):
                matched.append({
                    "guid": pl["guid"],
                    "name": pl["name"],
                    "coverId": pl["cover_id"],
                    "trackCount": 50,
                    "createdAt": now_ts,
                    "updatedAt": now_ts,
                })
                if len(matched) >= limit:
                    break
        return matched

    async def close(self) -> None:
        await self.client.aclose()
        await self.owntone.close()

    async def trigger_library_rescan(self, headers: list[tuple[str, str]], *, force: bool = False) -> dict[str, object]:
        """Trigger both trim.music shared-library scan (debounced) and OwnTone library rescan."""
        libs = self.index_cache.get_libraries()
        if not libs:
            return {"ok": False, "error": "no shared_library in music.db"}

        now = time.monotonic()
        if not force and (now - self._last_fnos_scan_at) < 4.0:
            try:
                owntone_ok = await self.owntone.trigger_rescan()
            except Exception:
                owntone_ok = False
            return {"ok": False, "fnos": False, "owntone": owntone_ok, "debounced": True}

        self._last_fnos_scan_at = now
        hdrs = self._session_headers(headers) + [("Content-Type", "application/json")]

        results = []
        for lib in libs:
            guid = lib.get("guid")
            if not guid:
                continue
            body = json.dumps({"guid": guid}).encode("utf-8")
            url_path = "/music/api/v1/shared-library/scan"
            authx = build_authx("POST", url_path, body_bytes=body)
            req_hdrs = hdrs + [("authx", authx)]
            try:
                r = await self.client.post(
                    f"http://localhost{url_path}",
                    headers=req_hdrs,
                    content=body,
                    timeout=8.0,
                )
                results.append({"ok": r.is_success and r.json().get("code") == 0})
            except Exception as exc:
                log.warning("Library scan request failed: %s", exc)
                results.append({"ok": False})
        fnos_ok = bool(results) and all(r.get("ok") for r in results)
        try:
            owntone_ok = await self.owntone.trigger_rescan()
        except Exception:
            log.warning("OwnTone scan request failed", exc_info=True)
            owntone_ok = False
        return {"ok": fnos_ok and owntone_ok, "fnos": fnos_ok, "owntone": owntone_ok}

    async def _run_upgrade_job(self, job: dict[str, Any], items: list[dict], headers: list[tuple[str, str]]) -> None:
        try:
            for item in items:
                guid = item["guid"]
                job["current"] = guid
                track = self.index_cache.get_track_by_guid(guid)
                outcome = {"guid": guid, "title": (track or {}).get("title", "未知曲目"), "checks": []}
                try:
                    if track is None:
                        raise ValueError("曲目未找到")
                    self._active_file_guids.add(guid)
                    try:
                        result = await enrich_local_track(
                            track["path"], track["title"], track["artist_str"],
                            need_cover=item["cover"], need_lyric=item["lyric"],
                            force_cover=item["cover"], force_lyric=item["lyric"],
                            album=str(track.get("album") or ""),
                            write_lock=self.library_write_lock,
                        )
                    finally:
                        self._active_file_guids.discard(guid)
                    if item["cover"]:
                        dimensions = result.get("cover_dimensions") or (0, 0)
                        outcome["checks"].append({
                            "ok": bool(result.get("wrote_cover")),
                            "message": f"封面已写入 · {dimensions[0]}×{dimensions[1]}" if result.get("wrote_cover")
                            else (result.get("cover_error") or "封面未更新"),
                        })
                    if item["lyric"]:
                        outcome["checks"].append({
                            "ok": bool(result.get("wrote_lyric")),
                            "message": "同步歌词已写入" if result.get("wrote_lyric")
                            else (result.get("lyric_error") or "歌词未更新"),
                        })
                except Exception:
                    log.exception("Track upgrade failed for %s", guid)
                    outcome["checks"].append({
                        "ok": False, "message": "音频文件处理失败" if track else "曲目已不在曲库中"
                    })
                job["complete"] += int(all(check["ok"] for check in outcome["checks"]))
                job["done"] += 1
                job.setdefault("results", []).append(outcome)
                _save_upgrade_job(job)
            job["current"] = None
            job["phase"] = "scanning"
            _save_upgrade_job(job)
            job["scan"] = await self.trigger_library_rescan(headers)
            job["phase"] = "finished"
        except Exception:
            log.exception("Library upgrade job failed")
            job["phase"] = "failed"
        finally:
            job["current"] = None
            _save_upgrade_job(job)

    @staticmethod
    def _session_headers(headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return [(k, v) for k, v in headers if k.lower() in ("authorization", "cookie")]

    async def _request_user(self, headers: list[tuple[str, str]]) -> dict[str, Any] | None:
        credentials = self._session_headers(headers)
        if not credentials:
            return None
        path = "/music/api/v1/user/me"
        response = await self.client.get(
            f"http://localhost{path}",
            headers=credentials + [("authx", build_authx("GET", path))],
            timeout=4.0,
        )
        if response.status_code in (401, 403):
            return None
        response.raise_for_status()
        data = response.json()
        user = data.get("data")
        if data.get("code") == 0 and isinstance(user, dict) and user.get("guid"):
            return user
        return None

    async def handle_internal_stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await self.handle_client(reader, writer, internal=True)

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, internal: bool = False
    ) -> None:
        try:
            req = await _read_http_request(reader)
            if req is None:
                return
            method, target, raw_headers, body = req
            parsed = urlsplit(target)
            path = parsed.path
            query = dict(parse_qsl(parsed.query, keep_blank_values=True))

            if internal:
                if method in ("GET", "HEAD") and path in ("/music/api/ext/local-stream", "/music/api/ext/online/stream"):
                    await self._handle_ext(writer, method, path, query, raw_headers, body)
                else:
                    await _write_json_response(writer, 404, {"ok": False, "error": "未找到接口"})
                return

            v_guid = query.get("guid", "") or query.get("trackGUID", "")
            v_match = re.fullmatch(r"fnos-(preview|ch)-([0-9a-f]{16})", v_guid)
            if method in ("GET", "HEAD") and v_match and path in (
                "/music/api/v1/track/metadata",
                "/music/api/v1/track/audio-info",
                "/music/api/v1/track/stream",
                "/music/api/v1/download/track",
                "/music/api/v1/lyric/list",
            ):
                user = await self._request_user(raw_headers)
                if not user:
                    await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                    return
                kind = v_match[1]
                is_download_req = (path == "/music/api/v1/download/track")

                raw_online_req = query.get("_raw") == "1"
                try:
                    v_title, v_artist = self._virtual_track_meta(v_guid)
                    local_hit = await asyncio.to_thread(self._find_existing_local_track, v_title, v_artist, "", False)
                except KeyError:
                    local_hit = None

                # If already downloaded & indexed in NAS library, serve audio/info/lyrics directly from NAS
                # (unless _raw=1 explicitly requests auditioning a candidate online version)
                if not raw_online_req and local_hit and local_hit.get("guid") and path in (
                    "/music/api/v1/download/track",
                    "/music/api/v1/track/stream",
                    "/music/api/v1/track/audio-info",
                    "/music/api/v1/lyric/list",
                ):
                    q_params = {"trackGUID": local_hit["guid"]} if path == "/music/api/v1/lyric/list" else {"guid": local_hit["guid"]}
                    if query.get("lan"):
                        q_params["lan"] = query["lan"]
                    local_q = urlencode(q_params)
                    fwd = _forward_headers(raw_headers)
                    up_req = self.client.build_request(method, f"http://localhost{path}?{local_q}", headers=fwd)
                    up_resp = await self.client.send(up_req, stream=True)
                    try:
                        await _stream_upstream_response(writer, up_resp)
                    finally:
                        await up_resp.aclose()
                    return

                if path.endswith("/lyric/list"):
                    lrc = await self._fetch_virtual_lyric(v_guid)
                    now_ts = int(time.time())
                    items = (
                        [{"guid": f"lrc-{v_guid}", "content": lrc, "source": 2, "offset": 0, "updatedAt": now_ts, "createdAt": now_ts}]
                        if lrc
                        else []
                    )
                    await _write_json_response(
                        writer,
                        200,
                        {"code": 0, "msg": "", "data": {"preferred": items[0]["guid"] if items else None, "list": items}},
                    )
                    return

                local_fav = bool((local_hit or {}).get("is_favorite"))

                if kind == "preview":
                    tid = v_match[2]
                    item = get_cached_track(tid) or get_cached_track(self.virtual_resolved.get(v_guid) or "")
                    if path.endswith("/stream") or is_download_req:
                        if method == "HEAD":
                            await self._handle_virtual_head_probe(writer, v_guid, is_download_req, is_preview=True)
                            return
                        try:
                            resolved_tid, state, meta = await self._prepare_virtual_stream_with_retry(v_guid, is_preview=True)
                        except KeyError as exc:
                            await _write_json_response(writer, 404, {"code": 99999, "msg": str(exc)})
                            return
                        except Exception as exc:
                            await _write_json_response(writer, 502, {"code": 99999, "msg": str(exc)})
                            return
                        if is_download_req and not raw_online_req and not self._is_tiny_range_probe(raw_headers):
                            self._schedule_mobile_download_import(v_guid, raw_headers, user)
                        await self._serve_online_stream(writer, method, resolved_tid, raw_headers, is_dl=is_download_req, prestarted=(state, meta))
                        return
                    if not item:
                        pmeta = get_preview_meta(tid)
                        if not pmeta:
                            await _write_json_response(writer, 404, {"code": 99999, "msg": "试听已过期，请重新检索"})
                            return
                        item = pmeta
                    duration = int(local_hit.get("duration_ms") or 0) if local_hit else int(item.get("duration_s") or 0) * 1000
                    fmt = str((local_hit or {}).get("suffix") or item.get("ext") or "mp3").lower()
                    if path == "/music/api/v1/track/audio-info":
                        size_b = int(item.get("size_bytes") or 0)
                        br = int(size_b * 8 / max(1, int(item.get("duration_s") or 1))) if size_b else (960000 if fmt == "flac" else 320000)
                        await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": {
                            "bitDepth": 16 if fmt == "flac" else 0,
                            "sampleRate": 44100,
                            "channel": 2,
                            "bitrate": br,
                            "codec": fmt,
                            "container": "",
                            "duration": duration,
                            "format": fmt,
                            "path": "",
                            "size": size_b,
                        }})
                        return
                    spec = {
                        "channel": int((local_hit or {}).get("channel") or 2),
                        "duration": duration,
                        "format": fmt,
                        "size": int((local_hit or {}).get("size") or item.get("size_bytes") or 0),
                        "bitrate": int((local_hit or {}).get("bitrate") or (960000 if fmt == "flac" else 320000)),
                        "sampleRate": int((local_hit or {}).get("sample_rate") or 44100),
                        "bitDepth": int((local_hit or {}).get("bit_depth") or (16 if fmt == "flac" else 0)),
                    }
                    pv_cover = (local_hit or {}).get("cover_guid") or f"fnos_pv_{tid}"
                    pv_artists, pv_album = self._resolve_artists_and_album_v1(
                        artist_str=str((local_hit or {}).get("artist_str") or item.get("singers", "")),
                        album_name=str((local_hit or {}).get("album") or item.get("album", "")),
                        cover_id=pv_cover,
                        local_hit=local_hit,
                    )
                    await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": {
                        "audioSpec": spec,
                        "track": {
                            "guid": v_guid,
                            "title": (local_hit or {}).get("title") or item.get("song_name", ""),
                            "duration": duration,
                            "coverId": pv_cover,
                            "artists": pv_artists,
                            "album": pv_album,
                            "genres": [],
                            "hasLyric": True,
                            "isFavorite": local_fav,
                            "inLibrary": bool(local_hit and local_hit.get("guid")),
                            "localGuid": str((local_hit or {}).get("guid") or ""),
                        },
                    }})
                    return

                vt = get_virtual_track(v_guid)
                if not vt:
                    await _write_json_response(writer, 404, {"code": 99999, "msg": "线上曲目已过期，请刷新页面"})
                    return
                if path.endswith("/stream") or is_download_req:
                    if method == "HEAD":
                        await self._handle_virtual_head_probe(writer, v_guid, is_download_req, is_preview=False)
                        return
                    try:
                        tid, state, meta = await self._prepare_virtual_stream_with_retry(v_guid, is_preview=False)
                    except KeyError:
                        await _write_json_response(writer, 404, {"code": 99999, "msg": "线上曲目已过期，请刷新页面"})
                        return
                    except Exception as exc:
                        await _write_json_response(writer, 502, {"code": 99999, "msg": str(exc)})
                        return
                    if is_download_req and not raw_online_req and not self._is_tiny_range_probe(raw_headers):
                        self._schedule_mobile_download_import(v_guid, raw_headers, user)
                    await self._serve_online_stream(writer, "GET", tid, raw_headers, is_dl=is_download_req, prestarted=(state, meta))
                    return
                if not local_hit:
                    self._schedule_prewarm(v_guid)
                duration = int((local_hit or {}).get("duration_ms") or vt.get("duration_ms") or 0)
                resolved_item = (self._get_valid_pinned(v_guid) or {}).get("item") or get_cached_track(self.virtual_resolved.get(v_guid) or "") or {}
                fmt = str((local_hit or {}).get("suffix") or resolved_item.get("ext") or "flac").lower()
                if path == "/music/api/v1/track/audio-info":
                    size_b = int(resolved_item.get("size_bytes") or 0)
                    await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": {
                        "bitDepth": 16 if fmt == "flac" else 0,
                        "sampleRate": 44100,
                        "channel": 2,
                        "bitrate": 960000 if fmt == "flac" else 320000,
                        "codec": fmt,
                        "container": "",
                        "duration": duration,
                        "format": fmt,
                        "path": "",
                        "size": size_b,
                    }})
                    return
                spec = {
                    "channel": int((local_hit or {}).get("channel") or 2),
                    "duration": duration,
                    "format": fmt,
                    "size": int((local_hit or {}).get("size") or resolved_item.get("size_bytes") or 0),
                    "bitrate": int((local_hit or {}).get("bitrate") or (960000 if fmt == "flac" else 320000)),
                    "sampleRate": int((local_hit or {}).get("sample_rate") or 44100),
                    "bitDepth": int((local_hit or {}).get("bit_depth") or (16 if fmt == "flac" else 0)),
                }
                ch_cover = (local_hit or {}).get("cover_guid") or f"fnos_ch_{v_match[2]}"
                ch_artists, ch_album = self._resolve_artists_and_album_v1(
                    artist_str=str((local_hit or {}).get("artist_str") or vt.get("artist", "")),
                    album_name=str((local_hit or {}).get("album") or vt.get("album", "")),
                    cover_id=ch_cover,
                    local_hit=local_hit,
                    artists_meta=vt.get("artists_meta"),
                    album_id=str(vt.get("album_id") or ""),
                )
                await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": {
                    "audioSpec": spec,
                    "track": {
                        "guid": v_guid,
                        "title": (local_hit or {}).get("title") or vt.get("title", ""),
                        "duration": duration,
                        "coverId": ch_cover,
                        "artists": ch_artists,
                        "album": ch_album,
                        "genres": [],
                        "hasLyric": True,
                        "isFavorite": local_fav,
                        "inLibrary": bool(local_hit and local_hit.get("guid")),
                        "localGuid": str((local_hit or {}).get("guid") or ""),
                    },
                }})
                return

            if method in ("GET", "HEAD") and path in (
                "/music/api/v1/static/cover",
                "/music/api/v1/static/cover/track",
                "/music/api/v1/static/cover/album",
                "/music/api/v1/static/cover/playlist",
                "/music/api/v1/static/cover/artist",
            ):
                cid = query.get("coverId", "") or query.get("guid", "")
                if cid.startswith(("fnos_ch_", "fnos-ch-", "fnos_pv_", "fnos-preview-", "fnos_pl_", "fnos-pl-", "fnos_oa_", "fnos-oa-", "fnos_oan_", "fnos-oan-", "fnos_oal_", "fnos-oal-", "fnos_oaln_", "fnos-oaln-")):
                    cover_url = ""
                    if cid.startswith(("fnos_ch_", "fnos-ch-")):
                        vguid = "fnos-ch-" + cid[-16:]
                        cover_url = str((get_virtual_track(vguid) or {}).get("cover_url") or "")
                    elif cid.startswith(("fnos_pv_", "fnos-preview-")):
                        tid = cid[-16:]
                        pv_item = get_cached_track(tid) or get_preview_meta(tid) or {}
                        cover_url = str(pv_item.get("cover_url") or "")
                        if not cover_url and pv_item.get("song_name"):
                            try:
                                ne_cov = await asyncio.wait_for(
                                    fetch_netease_cover_meta(
                                        str(pv_item.get("song_name") or ""),
                                        str(pv_item.get("singers") or ""),
                                        album=str(pv_item.get("album") or ""),
                                    ),
                                    timeout=3.5,
                                )
                                if ne_cov and ne_cov.get("cover_url"):
                                    cover_url = str(ne_cov["cover_url"])
                                    cached_obj = get_cached_track(tid)
                                    if cached_obj is not None and not cached_obj.get("cover_url"):
                                        cached_obj["cover_url"] = cover_url
                            except Exception:
                                cover_url = ""
                    elif cid.startswith(("fnos_oan_", "fnos-oan-")):
                        aname = get_online_artist_name(cid)
                        if aname:
                            try:
                                det = await asyncio.wait_for(fetch_artist_detail_by_name(aname, limit=1), timeout=4.0)
                                cover_url = str(det.get("cover_url") or "")
                            except Exception:
                                cover_url = ""
                    elif cid.startswith(("fnos_oa_", "fnos-oa-")):
                        meta = await get_online_artist_meta(cid)
                        cover_url = str((meta or {}).get("cover_url") or "")
                    elif cid.startswith(("fnos_oaln_", "fnos-oaln-")):
                        q_pair = get_online_album_query(cid)
                        if q_pair:
                            try:
                                det = await asyncio.wait_for(fetch_album_detail_by_query(q_pair[0], q_pair[1]), timeout=4.0)
                                cover_url = str(det.get("cover_url") or "")
                            except Exception:
                                cover_url = ""
                    elif cid.startswith(("fnos_oal_", "fnos-oal-")):
                        cover_url = await get_online_album_cover(cid)
                    else:
                        cover_url = await get_virtual_playlist_cover(cid)
                    if cover_url:
                        if "126.net" in cover_url and "param=" not in cover_url:
                            raw_w = query.get("w") or query.get("size") or ""
                            try:
                                req_w = max(120, min(800, int(raw_w))) if raw_w else (0 if _is_desktop_web_client(raw_headers) else 400)
                            except ValueError:
                                req_w = 0 if _is_desktop_web_client(raw_headers) else 400
                            if req_w > 0:
                                sep = "&" if "?" in cover_url else "?"
                                cover_url = f"{cover_url}{sep}param={req_w}y{req_w}"
                        img_res = await fetch_proxied_image(cover_url) if is_allowed_img_url(cover_url) else None
                        if img_res:
                            img_bytes, ctype = img_res
                            etag = f'"{hashlib.md5(img_bytes).hexdigest()}"'
                            inm = next((v.strip() for k, v in raw_headers if k.lower() == "if-none-match"), "")
                            if inm and (inm == etag or inm == f"W/{etag}" or inm == "*"):
                                await _write_http_response(
                                    writer, 304, [("ETag", etag), ("Cache-Control", "public, max-age=604800")], b""
                                )
                                return
                            await _write_http_response(
                                writer, 200, [("Content-Type", ctype), ("ETag", etag), ("Cache-Control", "public, max-age=604800")],
                                b"" if method == "HEAD" else img_bytes,
                            )
                            return
                    await _write_json_response(writer, 404, {"code": 99999, "msg": "cover not found"})
                    return

            # Fast zero-lock pass-through for media streams, downloads, and static assets
            if path.startswith(
                (
                    "/music/api/v1/track/stream",
                    "/music/api/v1/track/hls/",
                    "/music/api/v1/stream/",
                    "/music/api/v1/download/track",
                    "/music/api/v1/static/",
                    "/music/static/",
                )
            ):
                if path.startswith("/music/api/v1/track/hls/") and ("fnos-ch-" in target or "fnos-preview-" in target):
                    log.warning("MOBILE_V1_HLS_VIRTUAL target=%s", target)
                fwd = _forward_headers(raw_headers)
                up_req = self.client.build_request(
                    method, f"http://localhost{target}", headers=fwd, content=body or None
                )
                up_resp = await self.client.send(up_req, stream=True)
                try:
                    await _stream_upstream_response(writer, up_resp)
                finally:
                    await up_resp.aclose()
                return

            if path.startswith("/music/api/ext/"):
                if path == "/music/api/ext/local-stream":
                    await _write_json_response(writer, 404, {"ok": False, "error": "未找到接口"})
                    return
                if path != "/music/api/ext/overlay.js" or method not in ("GET", "HEAD"):
                    try:
                        user = await self._request_user(raw_headers)
                    except (httpx.HTTPError, ValueError, TypeError):
                        await _write_json_response(writer, 503, {"ok": False, "error": "暂时无法验证飞牛音乐登录状态"})
                        return
                    if user is None:
                        await _write_json_response(writer, 401, {"ok": False, "error": "请先登录飞牛音乐"})
                        return
                    if method not in ("GET", "HEAD") and user.get("role") != "admin":
                        await _write_json_response(writer, 403, {"ok": False, "error": "需要音乐管理员权限"})
                        return
                if method == "POST":
                    media_type = next((v for k, v in raw_headers if k.lower() == "content-type"), "")
                    if media_type.split(";", 1)[0].strip().lower() != "application/json":
                        await _write_json_response(writer, 415, {"ok": False, "error": "请求应使用 JSON"})
                        return
                await self._handle_ext(writer, method, path, query, raw_headers, body)
                return

            # HTML injection for /music shell pages
            is_html_candidate = method.upper() == "GET" and not path.startswith(
                ("/music/api/", "/music/static/")
            )
            if is_html_candidate:
                fwd = [
                    (k, v)
                    for k, v in _forward_headers(raw_headers)
                    if k.lower() not in ("if-none-match", "if-modified-since", "accept-encoding")
                ]
                resp = await self.client.get(f"http://localhost{target}", headers=fwd)
                ctype = resp.headers.get("content-type", "").lower()
                if resp.status_code == 200 and "text/html" in ctype:
                    html = resp.content.decode("utf-8", errors="replace")
                    html = html.replace(
                        'var e="dark",t="red",n=["dark"];',
                        'var e="dark",t="red",n=["dark","light"];',
                        1,
                    ).replace(
                        '"system"===e?"dark":e',
                        '"system"===e?(window.matchMedia&&window.matchMedia("(prefers-color-scheme: light)").matches?"light":"dark"):e',
                        1,
                    )
                    tag = '<script src="/music/api/ext/overlay.js?v=56" defer></script>'
                    if "overlay.js" not in html and "</body>" in html:
                        html = html.replace("</body>", f"{tag}</body>")
                    out_bytes = html.encode("utf-8")
                    out_hdrs = [
                        (k, v)
                        for k, v in resp.headers.multi_items()
                        if k.lower() not in ("content-encoding", "content-length", "etag")
                    ]
                    await _write_http_response(writer, resp.status_code, out_hdrs, out_bytes)
                    return
                out_hdrs = [
                    (k, v)
                    for k, v in resp.headers.multi_items()
                    if k.lower() not in ("content-encoding", "content-length")
                ]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            # Transparent native mobile v1 API injection for online playlists;
            # Desktop web / macOS app already has the Discover workspace, so avoid duplicating playlists in its sidebar.
            if path == "/music/api/v1/playlist/list" and method == "GET":
                fwd = _forward_headers(raw_headers)
                resp = await self.client.get(f"http://localhost{target}", headers=fwd)
                if resp.status_code == 200 and not _is_desktop_web_client(raw_headers):
                    try:
                        j = resp.json()
                        if j.get("code") == 0 and isinstance(j.get("data"), dict) and isinstance(j["data"].get("list"), list):
                            now_ts = int(time.time())
                            for pl_info in VIRTUAL_PLAYLISTS.values():
                                j["data"]["list"].append({
                                    "guid": pl_info["guid"],
                                    "name": pl_info["name"],
                                    "coverId": pl_info["cover_id"],
                                    "trackCount": 50,
                                    "createdAt": now_ts,
                                    "updatedAt": now_ts,
                                })
                            await _write_json_response(writer, 200, j)
                            return
                    except Exception:
                        pass
                out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            if path == "/music/api/v1/playlist/batch-detail" and method == "GET":
                guids_raw = [g.strip() for g in query.get("guids", "").split(",") if g.strip()]
                v_guids = [g for g in guids_raw if g in VIRTUAL_PLAYLISTS]
                if v_guids:
                    user = await self._request_user(raw_headers)
                    if not user:
                        await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                        return
                    real_guids = [g for g in guids_raw if g not in VIRTUAL_PLAYLISTS]
                    merged_list: list[dict[str, Any]] = []
                    if real_guids:
                        fwd = _forward_headers(raw_headers)
                        q_real = f"guids={','.join(real_guids)}"
                        resp = await self.client.get(f"http://localhost{path}?{q_real}", headers=fwd)
                        if resp.status_code == 200:
                            try:
                                j = resp.json()
                                if j.get("code") == 0 and isinstance(j.get("data"), dict):
                                    merged_list.extend(j["data"].get("list") or [])
                            except Exception:
                                pass
                    now_ts = int(time.time())
                    for vg in v_guids:
                        pl_info = VIRTUAL_PLAYLISTS[vg]
                        merged_list.append({
                            "guid": pl_info["guid"],
                            "name": pl_info["name"],
                            "coverId": pl_info["cover_id"],
                            "trackCount": 50,
                            "createdAt": now_ts,
                            "updatedAt": now_ts,
                        })
                    await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": {"list": merged_list}})
                    return

            if path == "/music/api/v1/playlist/detail" and method == "GET" and query.get("guid", "") in VIRTUAL_PLAYLISTS:
                user = await self._request_user(raw_headers)
                if not user:
                    await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                    return
                pl_info = VIRTUAL_PLAYLISTS[query["guid"]]
                now_ts = int(time.time())
                await _write_json_response(
                    writer,
                    200,
                    {
                        "code": 0,
                        "msg": "",
                        "data": {
                            "guid": pl_info["guid"],
                            "name": pl_info["name"],
                            "coverId": pl_info["cover_id"],
                            "trackCount": 50,
                            "createdAt": now_ts,
                            "updatedAt": now_ts,
                        },
                    },
                )
                return

            if path == "/music/api/v1/track/playlist-detail/list" and method == "GET" and query.get("playlistGUID", "") in VIRTUAL_PLAYLISTS:
                user = await self._request_user(raw_headers)
                if not user:
                    await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                    return
                pl_info = VIRTUAL_PLAYLISTS[query["playlistGUID"]]
                try:
                    page = max(1, int(query.get("page", "1") or "1"))
                except ValueError:
                    page = 1
                try:
                    raw_size = int(query.get("size", "50") or "50")
                except ValueError:
                    raw_size = 50
                try:
                    if raw_size <= 0:
                        size = 100
                        offset = 0
                    else:
                        size = max(1, min(100, raw_size))
                        offset = (page - 1) * size
                    detail = await fetch_playlist_detail(
                        pl_info["source"],
                        pl_info["pid"],
                        limit=size,
                        offset=offset,
                        existing_keys=self._existing_tracks_map(),
                    )
                    sliced = [
                        self._channel_track_to_v1(t, sort_idx=offset + idx)
                        for idx, t in enumerate(detail.get("tracks") or [], 1)
                    ]
                    total_cnt = int(detail.get("total") or len(sliced))
                    log.info(
                        "MOBILE_V1 playlist-detail/list guid=%s page=%s raw_size=%s returned=%s total=%s",
                        pl_info["guid"], page, raw_size, len(sliced), total_cnt,
                    )
                    await _write_json_response(
                        writer,
                        200,
                        {"code": 0, "msg": "", "data": {"total": total_cnt, "list": sliced}},
                    )
                except Exception as exc:
                    await _write_json_response(writer, 503, {"code": 99999, "msg": str(exc) or "在线歌单加载失败"})
                return

            if path == "/music/api/v1/download/track/detail" and method == "GET":
                dtg = str(query.get("trackGUID") or query.get("guid") or "").strip()
                if dtg.startswith(("fnos-ch-", "fnos-preview-")):
                    try:
                        v_title, v_artist = self._virtual_track_meta(dtg)
                        hit = await asyncio.to_thread(self._find_existing_local_track, v_title, v_artist, "", False)
                    except KeyError:
                        hit = None
                    if hit and hit.get("guid"):
                        q_params = dict(query)
                        q_params["trackGUID" if "trackGUID" in query else "guid"] = hit["guid"]
                        fwd = _forward_headers(raw_headers)
                        resp = await self.client.get(f"http://localhost{path}?{urlencode(q_params)}", headers=fwd)
                        out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                        await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                        return
                    log.info("MOBILE_V1_DL_DETAIL_VIRTUAL guid=%s", dtg)
                    await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": None})
                    return

            if method == "POST" and path in (
                "/music/api/v1/track/transcode",
                "/music/api/v1/track/transcode/quit",
                "/music/api/v1/download/track/transcode/delete",
            ) and body:
                try:
                    tc_payload = json.loads(body.decode("utf-8"))
                except Exception:
                    tc_payload = None
                tc_guid = ""
                if isinstance(tc_payload, dict):
                    tc_guid = str(tc_payload.get("trackGUID") or tc_payload.get("guid") or tc_payload.get("trackGuid") or "").strip()
                if tc_guid.startswith(("fnos-ch-", "fnos-preview-")):
                    if path == "/music/api/v1/track/transcode":
                        try:
                            v_title, v_artist = self._virtual_track_meta(tc_guid)
                            hit = await asyncio.to_thread(self._find_existing_local_track, v_title, v_artist, "", False)
                        except KeyError:
                            hit = None
                        if hit and hit.get("guid"):
                            new_tc = dict(tc_payload)
                            for tk in ("trackGUID", "guid", "trackGuid"):
                                if tk in new_tc:
                                    new_tc[tk] = hit["guid"]
                            new_body = json.dumps(new_tc, separators=(",", ":")).encode("utf-8")
                            fwd = [
                                (k, v) for k, v in _forward_headers(raw_headers)
                                if k.lower() not in ("content-length", "content-type", "authx")
                            ]
                            fwd.append(("Content-Type", "application/json"))
                            fwd.append(("authx", build_authx("POST", path, body_bytes=new_body)))
                            resp = await self.client.post(f"http://localhost{target}", headers=fwd, content=new_body)
                            out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                            await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                            return
                        log.info("MOBILE_V1_TRANSCODE_VIRTUAL path=%s guid=%s keys=%s", path, tc_guid, list((tc_payload or {}).keys()))
                        await _write_json_response(writer, 200, {"code": 99999, "msg": "在线曲目暂不支持蜂窝转码，请在设置中切换为原音直连"})
                        return
                    log.info("MOBILE_V1_TRANSCODE_CLEANUP_VIRTUAL path=%s guid=%s", path, tc_guid)
                    await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": None})
                    return

            if method == "POST" and path in (
                "/music/api/v1/favorite-track/create",
                "/music/api/v1/favorite-track/delete",
            ) and body:
                try:
                    fav_payload = json.loads(body.decode("utf-8"))
                except Exception:
                    fav_payload = None
                track_guid = str((fav_payload or {}).get("trackGUID") or "").strip()
                if track_guid.startswith(("fnos-ch-", "fnos-preview-")):
                    user = await self._request_user(raw_headers)
                    if not user:
                        await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                        return
                    if path == "/music/api/v1/favorite-track/create" and user.get("role") != "admin":
                        await _write_json_response(writer, 200, {"code": 99999, "msg": "需要音乐管理员权限才能下载线上曲目入库"})
                        return
                    try:
                        async def _do_fav_op():
                            if path == "/music/api/v1/favorite-track/create":
                                dl_res = await self._ensure_virtual_track_downloaded(track_guid, raw_headers)
                                if self._fav_tail.get(fav_key) is not asyncio.current_task():
                                    return 200, None, json.dumps({"code": 99999, "msg": "收藏操作已更新"}).encode()
                                local_guid = str(dl_res.get("guid") or "")
                                if not local_guid:
                                    return (200, None, json.dumps({"code": 99999, "msg": "歌曲已无损下载，曲库正在建立索引，请稍后再点收藏"}, ensure_ascii=False).encode("utf-8"))
                            else:
                                title, artist = self._virtual_track_meta(track_guid)
                                existing = await asyncio.to_thread(self._find_existing_local_track, title, artist, "", True)
                                if not existing or not existing.get("guid"):
                                    return (200, None, json.dumps({"code": 0, "msg": "", "data": None}, ensure_ascii=False).encode("utf-8"))
                                local_guid = str(existing["guid"])

                            new_body = json.dumps({"trackGUID": local_guid}, separators=(",", ":")).encode("utf-8")
                            fwd = [
                                (k, v)
                                for k, v in _forward_headers(raw_headers)
                                if k.lower() not in ("content-length", "content-type", "authx")
                            ]
                            fwd.append(("Content-Type", "application/json"))
                            fwd.append(("authx", build_authx("POST", path, body_bytes=new_body)))
                            resp = await self.client.post(f"http://localhost{target}", headers=fwd, content=new_body)
                            if resp.status_code == 200:
                                try:
                                    fj = resp.json()
                                    if isinstance(fj, dict) and fj.get("code") == 0:
                                        await asyncio.to_thread(self.index_cache.get, force=True)
                                        if path == "/music/api/v1/favorite-track/create":
                                            fj["localGuid"] = local_guid
                                            return (200, None, json.dumps(fj, ensure_ascii=False).encode("utf-8"))
                                except Exception:
                                    pass
                            out_hdrs = [
                                (k, v)
                                for k, v in resp.headers.multi_items()
                                if k.lower() not in ("content-encoding", "content-length")
                            ]
                            return (resp.status_code, out_hdrs, resp.content)

                        fav_key = (str(user.get("guid") or user.get("id") or ""), track_guid)
                        fav_task = self._enqueue_favorite(fav_key, _do_fav_op)
                        try:
                            st_code, out_hdrs, resp_bytes = await asyncio.wait_for(asyncio.shield(fav_task), timeout=75.0 if fav_payload.get("waitForResult") else 11.0)
                        except asyncio.TimeoutError:
                            log.info("MOBILE_BG_FAV_DEFERRED track=%s op=%s", track_guid, path)
                            await _write_json_response(
                                writer,
                                200,
                                {"code": 99999, "pending": True, "msg": "收藏操作正在后台处理，请稍后刷新确认"},
                            )
                            return
                        if out_hdrs is None:
                            await _write_http_response(
                                writer,
                                st_code,
                                [("Content-Type", "application/json; charset=utf-8"), ("Cache-Control", "no-store")],
                                resp_bytes,
                            )
                        else:
                            await _write_http_response(writer, st_code, out_hdrs, resp_bytes)
                    except KeyError as exc:
                        await _write_json_response(writer, 200, {"code": 99999, "msg": str(exc)})
                    except Exception as exc:
                        log.warning("Virtual track favorite failed %s: %s", track_guid, exc)
                        await _write_json_response(writer, 200, {"code": 99999, "msg": f"下载或收藏失败: {exc}"})
                    return

            if method == "POST" and path in (
                "/music/api/v1/playlist/create",
                "/music/api/v1/playlist/edit",
                "/music/api/v1/playlist/delete",
                "/music/api/v1/playlist/add-track",
                "/music/api/v1/playlist/remove-track",
            ) and body:
                try:
                    pl_payload = json.loads(body.decode("utf-8"))
                except Exception:
                    pl_payload = None
                if isinstance(pl_payload, dict):
                    pl_guid = str(pl_payload.get("guid") or pl_payload.get("playlistGUID") or "").strip()
                    if pl_guid.startswith(("fnos-pl-", "fnos-oa-")):
                        await _write_json_response(writer, 200, {"code": 99999, "msg": "在线榜单为只读，请添加到自己的歌单"})
                        return
                    raw_tguids = pl_payload.get("trackGUIDs")
                    single_tguid = str(pl_payload.get("trackGUID") or "").strip()
                    has_v_in_list = isinstance(raw_tguids, list) and any(
                        str(g).strip().startswith(("fnos-ch-", "fnos-preview-")) for g in raw_tguids
                    )
                    has_v_single = single_tguid.startswith(("fnos-ch-", "fnos-preview-"))
                    if path in ("/music/api/v1/playlist/add-track", "/music/api/v1/playlist/create") and (has_v_in_list or has_v_single):
                        user = await self._request_user(raw_headers)
                        if not user:
                            await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                            return
                        if user.get("role") != "admin":
                            await _write_json_response(writer, 200, {"code": 99999, "msg": "需要音乐管理员权限才能下载线上曲目入库"})
                            return
                        try:
                            async def _do_pl_op():
                                to_resolve: list[str] = []
                                if isinstance(raw_tguids, list):
                                    to_resolve.extend(str(g or "").strip() for g in raw_tguids)
                                if has_v_single:
                                    to_resolve.append(single_tguid)
                                batch_map = await self._ensure_virtual_tracks_batch(to_resolve, raw_headers)

                                updated_payload = dict(pl_payload)
                                if isinstance(raw_tguids, list):
                                    new_list: list[str] = []
                                    for g in raw_tguids:
                                        gs = str(g or "").strip()
                                        lg = batch_map.get(gs, gs)
                                        if lg and lg not in new_list:
                                            new_list.append(lg)
                                    updated_payload["trackGUIDs"] = new_list
                                if has_v_single:
                                    updated_payload["trackGUID"] = batch_map.get(single_tguid, single_tguid)

                                new_body = json.dumps(updated_payload, separators=(",", ":")).encode("utf-8")
                                fwd = [
                                    (k, v)
                                    for k, v in _forward_headers(raw_headers)
                                    if k.lower() not in ("content-length", "content-type", "authx")
                                ]
                                fwd.append(("Content-Type", "application/json"))
                                fwd.append(("authx", build_authx("POST", path, body_bytes=new_body)))
                                resp = await self.client.post(f"http://localhost{target}", headers=fwd, content=new_body)
                                if resp.status_code == 200:
                                    try:
                                        if resp.json().get("code") == 0:
                                            await asyncio.to_thread(self.index_cache.get, force=True)
                                    except Exception:
                                        pass
                                out_hdrs = [
                                    (k, v)
                                    for k, v in resp.headers.multi_items()
                                    if k.lower() not in ("content-encoding", "content-length")
                                ]
                                return (resp.status_code, out_hdrs, resp.content)

                            pl_task = self._track_bg_task(_do_pl_op(), label=f"playlist:{pl_guid or 'new'}")
                            try:
                                st_code, out_hdrs, resp_bytes = await asyncio.wait_for(asyncio.shield(pl_task), timeout=11.0)
                            except asyncio.TimeoutError:
                                log.info("MOBILE_BG_PL_DEFERRED playlist=%s op=%s", pl_guid or "new", path)
                                await _write_json_response(
                                    writer,
                                    200,
                                    {"code": 99999, "msg": "歌曲正在后台无损下载并入库，完成后将自动加入歌单"},
                                )
                                return
                            await _write_http_response(writer, st_code, out_hdrs, resp_bytes)
                        except KeyError as exc:
                            await _write_json_response(writer, 200, {"code": 99999, "msg": str(exc)})
                        except Exception as exc:
                            log.warning("Virtual track playlist %s failed: %s", path, exc)
                            await _write_json_response(writer, 200, {"code": 99999, "msg": f"下载入库并加入歌单失败: {exc}"})
                        return
                    if any(
                        str(x).startswith(("fnos-pl-", "fnos-ch-", "fnos-preview-", "fnos-oa-"))
                        for x in ([single_tguid] + (raw_tguids if isinstance(raw_tguids, list) else []))
                        if x
                    ):
                        await _write_json_response(writer, 200, {"code": 99999, "msg": "在线榜单或未入库曲目不可直接编辑"})
                        return

            if path == "/music/api/v1/search/suggest" and method == "GET":
                fwd = _forward_headers(raw_headers)
                q_kw = (query.get("q") or query.get("keyword") or query.get("query") or "").strip()

                async def _suggest_artists_safe():
                    if not q_kw:
                        return []
                    try:
                        return await asyncio.wait_for(search_online_artists(q_kw, limit=4), timeout=1.5)
                    except Exception:
                        return []

                resp, online_tracks, online_artists = await asyncio.gather(
                    self.client.get(f"http://localhost{target}", headers=fwd),
                    self._search_online_cached(q_kw, timeout_s=1.5, fast=True),
                    _suggest_artists_safe(),
                )
                if resp.status_code == 200 and q_kw:
                    try:
                        j = resp.json()
                        data = j.get("data")
                        if j.get("code") == 0 and isinstance(data, dict):
                            tr_blk = data.setdefault("track", {"total": 0, "items": []})
                            tr_items = tr_blk.setdefault("items", [])
                            seen_tr = {
                                _norm_match_key(
                                    t.get("title", ""),
                                    " / ".join(a.get("name", "") for a in (t.get("artists") or []) if a.get("name")),
                                )
                                for t in tr_items
                            }
                            tr_added = 0
                            existing_map = self._existing_tracks_map()
                            for idx_item, it in enumerate(online_tracks, 1):
                                if tr_added >= 10:
                                    break
                                mk = _norm_match_key(it.get("song_name", ""), it.get("singers", ""))
                                if mk in seen_tr:
                                    continue
                                seen_tr.add(mk)
                                tr_items.append(self._online_search_item_to_v1(it, idx_item, existing_map=existing_map))
                                tr_added += 1
                            if tr_added:
                                tr_blk["total"] = int(tr_blk.get("total") or max(0, len(tr_items) - tr_added)) + tr_added
                            tr_items[:] = _rank_search_tracks(tr_items, q_kw)

                            ar_blk = data.setdefault("artist", {"total": 0, "items": []})
                            ar_items = ar_blk.setdefault("items", [])
                            seen_ar = {str(a.get("name") or "").strip().lower() for a in ar_items}
                            ar_added = 0
                            for oa in online_artists:
                                aname = oa["name"].strip().lower()
                                if aname in seen_ar:
                                    continue
                                seen_ar.add(aname)
                                ar_items.append({
                                    "guid": oa["guid"],
                                    "name": oa["name"],
                                    "coverId": oa["cover_id"],
                                    "albumCount": oa["album_count"],
                                    "trackCount": oa["track_count"],
                                })
                                ar_added += 1
                            if ar_added:
                                ar_blk["total"] = int(ar_blk.get("total") or max(0, len(ar_items) - ar_added)) + ar_added

                            pl_blk = data.setdefault("playlist", {"total": 0, "items": []})
                            pl_items = pl_blk.setdefault("items", [])
                            seen_pl = {str(p.get("guid") or "") for p in pl_items}
                            pl_added = 0
                            for vp in self._matching_virtual_playlists(q_kw, limit=6):
                                if vp["guid"] not in seen_pl:
                                    pl_items.append(vp)
                                    pl_added += 1
                            if pl_added:
                                pl_blk["total"] = int(pl_blk.get("total") or max(0, len(pl_items) - pl_added)) + pl_added

                            log.info(
                                "MOBILE_V1 search/suggest q=%r +%d tracks +%d artists +%d playlists",
                                q_kw, tr_added, ar_added, pl_added,
                            )
                            await _write_json_response(writer, 200, j)
                            return
                    except Exception:
                        pass
                out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            if path in ("/music/api/v1/search/track", "/music/api/v1/search/tracks/best", "/music/api/v1/track/search") and method == "GET":
                fwd = _forward_headers(raw_headers)
                q_kw = (query.get("q") or query.get("keyword") or "").strip()
                try:
                    page = int(query.get("page", "1") or "1")
                except ValueError:
                    page = 1

                async def _search_online_safe():
                    if not q_kw or page != 1:
                        return []
                    return await self._search_online_cached(q_kw, timeout_s=3.5, fast=True)

                resp, online_items = await asyncio.gather(
                    self.client.get(f"http://localhost{target}", headers=fwd),
                    _search_online_safe(),
                )
                if resp.status_code == 200 and online_items:
                    try:
                        j = resp.json()
                        if j.get("code") == 0 and isinstance(j.get("data"), dict):
                            lst = j["data"].get("list")
                            if not isinstance(lst, list) and isinstance(j["data"].get("items"), list):
                                lst = j["data"]["items"]
                            if isinstance(lst, list):
                                seen_keys = {
                                    _norm_match_key(
                                        t.get("title", ""),
                                        " / ".join(a.get("name", "") for a in (t.get("artists") or []) if a.get("name")),
                                    )
                                    for t in lst
                                }
                                existing_map = self._existing_tracks_map()
                                added = 0
                                for idx_item, it in enumerate(online_items, 1):
                                    if added >= 20:
                                        break
                                    mk = _norm_match_key(it.get("song_name", ""), it.get("singers", ""))
                                    if mk in seen_keys:
                                        continue
                                    seen_keys.add(mk)
                                    lst.append(self._online_search_item_to_v1(it, idx_item, existing_map=existing_map))
                                    added += 1
                                lst[:] = _rank_search_tracks(lst, q_kw)
                                if added and "total" in j["data"]:
                                    j["data"]["total"] = int(j["data"].get("total") or len(lst) - added) + added
                                log.info("MOBILE_V1 %s q=%r +%d tracks (ranked)", path, q_kw, added)
                                await _write_json_response(writer, 200, j)
                                return
                    except Exception as exc:
                        log.warning("MOBILE_V1 %s merge failed q=%r: %s", path, q_kw, exc)
                elif resp.status_code == 200 and q_kw and page == 1:
                    log.info("MOBILE_V1 %s q=%r +0 tracks (online_empty)", path, q_kw)
                out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            if path == "/music/api/v1/search/artist" and method == "GET":
                fwd = _forward_headers(raw_headers)
                q_kw = (query.get("q") or query.get("keyword") or query.get("query") or "").strip()
                try:
                    page = int(query.get("page", "1") or "1")
                except ValueError:
                    page = 1

                async def _search_ar_safe():
                    if not q_kw or page != 1:
                        return []
                    try:
                        return await asyncio.wait_for(search_online_artists(q_kw, limit=12), timeout=3.0)
                    except Exception:
                        return []

                resp, online_artists = await asyncio.gather(
                    self.client.get(f"http://localhost{target}", headers=fwd),
                    _search_ar_safe(),
                )
                if resp.status_code == 200 and online_artists:
                    try:
                        j = resp.json()
                        if j.get("code") == 0 and isinstance(j.get("data"), dict) and isinstance(j["data"].get("list"), list):
                            lst = j["data"]["list"]
                            local_by_name = {
                                str(a.get("name") or "").strip().lower(): a
                                for a in lst
                                if str(a.get("name") or "").strip()
                            }
                            seen_ar = set(local_by_name.keys())
                            added = 0
                            for oa in online_artists:
                                aname = oa["name"].strip().lower()
                                if aname in seen_ar:
                                    local_item = local_by_name.get(aname)
                                    if isinstance(local_item, dict):
                                        local_item["trackCount"] = max(int(local_item.get("trackCount") or 0), int(oa["track_count"] or 0))
                                        local_item["albumCount"] = max(int(local_item.get("albumCount") or 0), int(oa["album_count"] or 0))
                                    continue
                                seen_ar.add(aname)
                                lst.append({
                                    "guid": oa["guid"],
                                    "name": oa["name"],
                                    "coverId": oa["cover_id"],
                                    "albumCount": oa["album_count"],
                                    "trackCount": oa["track_count"],
                                })
                                added += 1
                            if added:
                                j["data"]["total"] = int(j["data"].get("total") or len(lst) - added) + added
                            log.info("MOBILE_V1 search/artist q=%r +%d artists", q_kw, added)
                            await _write_json_response(writer, 200, j)
                            return
                    except Exception:
                        pass
                out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            if path == "/music/api/v1/search/playlist" and method == "GET":
                fwd = _forward_headers(raw_headers)
                q_kw = (query.get("q") or query.get("keyword") or query.get("query") or "").strip()
                resp = await self.client.get(f"http://localhost{target}", headers=fwd)
                matched_pls = self._matching_virtual_playlists(q_kw, limit=10)
                if resp.status_code == 200 and matched_pls and int(query.get("page", "1") or "1") == 1:
                    try:
                        j = resp.json()
                        if j.get("code") == 0 and isinstance(j.get("data"), dict) and isinstance(j["data"].get("list"), list):
                            lst = j["data"]["list"]
                            seen_pl = {str(p.get("guid") or "") for p in lst}
                            added = 0
                            for vp in matched_pls:
                                if vp["guid"] not in seen_pl:
                                    lst.append(vp)
                                    added += 1
                            if added:
                                j["data"]["total"] = int(j["data"].get("total") or len(lst) - added) + added
                            await _write_json_response(writer, 200, j)
                            return
                    except Exception:
                        pass
                out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            if path == "/music/api/v1/artist/detail" and method == "GET":
                aguid = query.get("guid", "").strip()
                if aguid.startswith(("fnos-oa-", "fnos-oan-")):
                    user = await self._request_user(raw_headers)
                    if not user:
                        await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                        return
                    meta = None
                    if aguid.startswith("fnos-oa-"):
                        meta = await get_online_artist_meta(aguid)
                    else:
                        aname = get_online_artist_name(aguid)
                        if aname:
                            try:
                                detail = await asyncio.wait_for(fetch_artist_detail_by_name(aname, limit=1), timeout=4.0)
                                aid = str(detail.get("id") or "")
                                meta = {
                                    "guid": aguid,
                                    "name": str(detail.get("name") or aname),
                                    "cover_id": f"fnos_oa_{aid}" if aid.isdigit() else "",
                                    "album_count": int(detail.get("album_size") or 0),
                                    "track_count": int(detail.get("music_size") or 0),
                                }
                            except Exception:
                                meta = {"guid": aguid, "name": aname, "cover_id": "", "album_count": 0, "track_count": 0}
                    if not meta:
                        await _write_json_response(writer, 404, {"code": 99999, "msg": "在线歌手未找到"})
                        return
                    await _write_json_response(
                        writer,
                        200,
                        {
                            "code": 0,
                            "msg": "",
                            "data": {
                                "guid": meta["guid"],
                                "name": meta["name"],
                                "coverId": meta["cover_id"],
                                "albumCount": meta["album_count"],
                                "trackCount": meta["track_count"],
                            },
                        },
                    )
                    return

                if aguid and not _is_desktop_web_client(raw_headers):
                    fwd = _forward_headers(raw_headers)
                    resp = await self.client.get(f"http://localhost{target}", headers=fwd)
                    if resp.status_code == 200:
                        try:
                            j = resp.json()
                            data = j.get("data")
                            if j.get("code") == 0 and isinstance(data, dict):
                                aname = str(data.get("name") or "").strip()
                                if aname:
                                    oa_hits = await asyncio.wait_for(search_online_artists(aname, limit=3), timeout=2.5)
                                    exact = next(
                                        (h for h in oa_hits if h["name"].strip().casefold() == aname.casefold()),
                                        None,
                                    )
                                    if exact:
                                        data["trackCount"] = max(int(data.get("trackCount") or 0), int(exact["track_count"] or 0))
                                        data["albumCount"] = max(int(data.get("albumCount") or 0), int(exact["album_count"] or 0))
                                        await _write_json_response(writer, 200, j)
                                        return
                        except Exception:
                            pass
                    out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                    await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                    return

            if path == "/music/api/v1/album/artist-detail/list" and method == "GET":
                artist_guid = query.get("artistGUID", "").strip()
                if artist_guid.startswith(("fnos-oa-", "fnos-oan-")):
                    user = await self._request_user(raw_headers)
                    if not user:
                        await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                        return
                    try:
                        page = max(1, int(query.get("page", "1") or "1"))
                    except ValueError:
                        page = 1
                    try:
                        raw_size = int(query.get("size", "30") or "30")
                    except ValueError:
                        raw_size = 30
                    size = 50 if raw_size <= 0 else max(1, min(100, raw_size))
                    offset = 0 if raw_size <= 0 else (page - 1) * size
                    try:
                        if artist_guid.startswith("fnos-oa-"):
                            al_res = await asyncio.wait_for(
                                fetch_artist_albums(artist_guid[len("fnos-oa-"):], limit=size, offset=offset),
                                timeout=5.0,
                            )
                        else:
                            aname = get_online_artist_name(artist_guid)
                            if not aname:
                                raise RuntimeError("在线歌手信息已过期")
                            al_res = await asyncio.wait_for(
                                fetch_artist_albums_by_name(aname, limit=size, offset=offset),
                                timeout=5.0,
                            )
                        al_items = []
                        for al in al_res.get("albums") or []:
                            ar_objs, _ = self._resolve_artists_and_album_v1(
                                artist_str=" / ".join(a.get("name", "") for a in (al.get("artists_meta") or [])),
                                album_name=al.get("name") or "",
                                cover_id=al.get("cover_id") or "",
                                artists_meta=al.get("artists_meta"),
                                album_id=str(al.get("id") or ""),
                            )
                            al_items.append({
                                "guid": al["guid"],
                                "name": al["name"],
                                "coverId": al["cover_id"],
                                "originalReleaseYear": al.get("year"),
                                "trackCount": int(al.get("track_count") or 0),
                                "artists": ar_objs,
                            })
                        await _write_json_response(
                            writer,
                            200,
                            {"code": 0, "msg": "", "data": {"total": int(al_res.get("total") or len(al_items)), "list": al_items}},
                        )
                    except Exception as exc:
                        log.warning("Online artist albums failed for %s: %s", artist_guid, exc)
                        await _write_json_response(writer, 200, {"code": 0, "msg": "", "data": {"total": 0, "list": []}})
                    return

                fwd = _forward_headers(raw_headers)
                resp = await self.client.get(f"http://localhost{target}", headers=fwd)
                if resp.status_code == 200 and artist_guid and not _is_desktop_web_client(raw_headers):
                    try:
                        j = resp.json()
                        data = j.get("data")
                        if j.get("code") == 0 and isinstance(data, dict) and isinstance(data.get("list"), list):
                            aname = ""
                            idx_data = self.index_cache.get()
                            for nm, info in (idx_data.get("artists_by_name") or {}).items():
                                if str(info.get("guid") or "") == artist_guid:
                                    aname = str(info.get("name") or nm).strip()
                                    break
                            if not aname:
                                det_resp = await self.client.get(
                                    f"http://localhost/music/api/v1/artist/detail?guid={quote(artist_guid)}",
                                    headers=fwd,
                                )
                                if det_resp.status_code == 200:
                                    aname = str(((det_resp.json() or {}).get("data") or {}).get("name") or "").strip()
                            if aname:
                                oa_hits = await asyncio.wait_for(search_online_artists(aname, limit=3), timeout=2.5)
                                exact = next(
                                    (h for h in oa_hits if h["name"].strip().casefold() == aname.casefold()),
                                    None,
                                )
                                if exact:
                                    try:
                                        page = max(1, int(query.get("page", "1") or "1"))
                                    except ValueError:
                                        page = 1
                                    try:
                                        raw_size = int(query.get("size", "30") or "30")
                                    except ValueError:
                                        raw_size = 30
                                    size = 50 if raw_size <= 0 else max(1, min(100, raw_size))
                                    offset = 0 if raw_size <= 0 else (page - 1) * size
                                    al_res = await asyncio.wait_for(
                                        fetch_artist_albums(exact["id"], limit=size, offset=offset),
                                        timeout=5.0,
                                    )
                                    lst = data["list"]
                                    seen_al = {_norm_title_only(str(a.get("name") or "")) for a in lst}
                                    added = 0
                                    for al in al_res.get("albums") or []:
                                        al_key = _norm_title_only(str(al.get("name") or ""))
                                        if al_key and al_key in seen_al:
                                            continue
                                        if al_key:
                                            seen_al.add(al_key)
                                        ar_objs, _ = self._resolve_artists_and_album_v1(
                                            artist_str=" / ".join(a.get("name", "") for a in (al.get("artists_meta") or [])),
                                            album_name=al.get("name") or "",
                                            cover_id=al.get("cover_id") or "",
                                            artists_meta=al.get("artists_meta"),
                                            album_id=str(al.get("id") or ""),
                                        )
                                        lst.append({
                                            "guid": al["guid"],
                                            "name": al["name"],
                                            "coverId": al["cover_id"],
                                            "originalReleaseYear": al.get("year"),
                                            "trackCount": int(al.get("track_count") or 0),
                                            "artists": ar_objs,
                                        })
                                        added += 1
                                    if added:
                                        data["total"] = max(int(data.get("total") or 0), int(al_res.get("total") or 0), len(lst))
                                        log.info("MOBILE_V1 merge local artist albums %s (%s) +%d albums", artist_guid, aname, added)
                                        await _write_json_response(writer, 200, j)
                                        return
                    except Exception as exc:
                        log.warning("Local artist online album merge failed for %s: %s", artist_guid, exc)
                out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            if path in ("/music/api/v1/album/detail", "/music/api/v1/track/album-detail/list") and method == "GET":
                al_guid = (query.get("guid") or query.get("albumGUID") or "").strip()
                if al_guid.startswith(("fnos-oal-", "fnos-oaln-")):
                    user = await self._request_user(raw_headers)
                    if not user:
                        await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                        return
                    try:
                        existing_map = self._existing_tracks_map()
                        if al_guid.startswith("fnos-oal-"):
                            al_id = al_guid[len("fnos-oal-"):]
                            detail = await asyncio.wait_for(
                                fetch_album_detail(al_id, existing_keys=existing_map),
                                timeout=5.0,
                            )
                        else:
                            q_pair = get_online_album_query(al_guid)
                            if not q_pair:
                                raise RuntimeError("在线专辑信息已过期")
                            detail = await asyncio.wait_for(
                                fetch_album_detail_by_query(q_pair[0], q_pair[1], existing_keys=existing_map),
                                timeout=5.0,
                            )
                            al_id = str(detail.get("id") or "")
                        v1_tracks = [
                            self._channel_track_to_v1(ot, sort_idx=idx)
                            for idx, ot in enumerate(detail.get("tracks") or [], 1)
                        ]
                        for vt_item in v1_tracks:
                            vt_item["album"]["guid"] = al_guid
                        if path == "/music/api/v1/album/detail":
                            artists_obj, _ = self._resolve_artists_and_album_v1(
                                artist_str=" / ".join(a.get("name", "") for a in (detail.get("artists_meta") or [])),
                                album_name=str(detail.get("name") or ""),
                                cover_id=f"fnos_oal_{al_id}" if al_id.isdigit() else "",
                                artists_meta=detail.get("artists_meta"),
                                album_id=al_id,
                            )
                            await _write_json_response(
                                writer,
                                200,
                                {
                                    "code": 0,
                                    "msg": "",
                                    "data": {
                                        "guid": al_guid,
                                        "name": detail.get("name") or "未知专辑",
                                        "coverId": f"fnos_oal_{al_id}" if al_id.isdigit() else "",
                                        "originalReleaseYear": detail.get("year"),
                                        "trackCount": len(v1_tracks),
                                        "artists": artists_obj,
                                        "tracks": v1_tracks,
                                    },
                                },
                            )
                        else:
                            try:
                                page = max(1, int(query.get("page", "1") or "1"))
                            except ValueError:
                                page = 1
                            try:
                                raw_size = int(query.get("size", "120") or "120")
                            except ValueError:
                                raw_size = 120
                            if raw_size <= 0:
                                sliced = v1_tracks
                            else:
                                size = max(1, min(200, raw_size))
                                offset = (page - 1) * size
                                sliced = v1_tracks[offset : offset + size]
                            await _write_json_response(
                                writer,
                                200,
                                {"code": 0, "msg": "", "data": {"total": len(v1_tracks), "list": sliced}},
                            )
                    except Exception as exc:
                        await _write_json_response(writer, 503, {"code": 99999, "msg": str(exc) or "在线专辑加载失败"})
                    return

            if path == "/music/api/v1/track/artist-detail/list" and method == "GET":
                artist_guid = query.get("artistGUID", "").strip()
                if artist_guid.startswith(("fnos-oa-", "fnos-oan-")):
                    user = await self._request_user(raw_headers)
                    if not user:
                        await _write_json_response(writer, 401, {"code": 99999, "msg": "请先登录飞牛音乐"})
                        return
                    try:
                        page = max(1, int(query.get("page", "1") or "1"))
                    except ValueError:
                        page = 1
                    try:
                        raw_size = int(query.get("size", "50") or "50")
                    except ValueError:
                        raw_size = 50
                    try:
                        if raw_size <= 0:
                            size = 100
                            offset = 0
                        else:
                            size = max(1, min(100, raw_size))
                            offset = (page - 1) * size
                        if artist_guid.startswith("fnos-oa-"):
                            aid = artist_guid[len("fnos-oa-"):]
                            detail = await asyncio.wait_for(
                                fetch_artist_detail(aid, limit=size, offset=offset, existing_keys=self._existing_tracks_map()),
                                timeout=5.0,
                            )
                        else:
                            aname = get_online_artist_name(artist_guid)
                            if not aname:
                                raise RuntimeError("在线歌手信息已过期")
                            detail = await asyncio.wait_for(
                                fetch_artist_detail_by_name(aname, limit=size, offset=offset, existing_keys=self._existing_tracks_map()),
                                timeout=5.0,
                            )
                        sliced = [
                            self._channel_track_to_v1(ot, album_prefix="在线 · ", sort_idx=offset + idx)
                            for idx, ot in enumerate(detail.get("tracks") or [], 1)
                        ]
                        total_cnt = int(detail.get("total") or len(sliced))
                        log.info("MOBILE_V1 artist-detail/list %s page=%s -> %d/%d tracks", artist_guid, page, len(sliced), total_cnt)
                        await _write_json_response(
                            writer, 200, {"code": 0, "msg": "", "data": {"total": total_cnt, "list": sliced}}
                        )
                    except Exception as exc:
                        await _write_json_response(writer, 503, {"code": 99999, "msg": str(exc) or "在线歌手曲目加载失败"})
                    return

                fwd = _forward_headers(raw_headers)
                resp = await self.client.get(f"http://localhost{target}", headers=fwd)
                has_subfilter = bool((query.get("albumGUID") or "").strip() or (query.get("genreGUID") or "").strip())
                if resp.status_code == 200 and artist_guid and not has_subfilter and not _is_desktop_web_client(raw_headers):
                    try:
                        j = resp.json()
                        data = j.get("data")
                        if j.get("code") == 0 and isinstance(data, dict) and isinstance(data.get("list"), list):
                            aname = ""
                            idx_data = self.index_cache.get()
                            for nm, info in (idx_data.get("artists_by_name") or {}).items():
                                if str(info.get("guid") or "") == artist_guid:
                                    aname = str(info.get("name") or nm).strip()
                                    break
                            if not aname:
                                det_resp = await self.client.get(
                                    f"http://localhost/music/api/v1/artist/detail?guid={quote(artist_guid)}",
                                    headers=fwd,
                                )
                                if det_resp.status_code == 200:
                                    aname = str(((det_resp.json() or {}).get("data") or {}).get("name") or "").strip()
                            if aname:
                                oa_hits = await asyncio.wait_for(search_online_artists(aname, limit=3), timeout=2.5)
                                exact = next(
                                    (h for h in oa_hits if h["name"].strip().casefold() == aname.casefold()),
                                    None,
                                )
                                if exact:
                                    try:
                                        page = max(1, int(query.get("page", "1") or "1"))
                                    except ValueError:
                                        page = 1
                                    try:
                                        raw_size = int(query.get("size", "50") or "50")
                                    except ValueError:
                                        raw_size = 50
                                    size = 100 if raw_size <= 0 else max(1, min(100, raw_size))
                                    offset = 0 if raw_size <= 0 else (page - 1) * size
                                    detail = await asyncio.wait_for(
                                        fetch_artist_detail(
                                            exact["id"],
                                            name_hint=exact["name"],
                                            limit=size,
                                            offset=offset,
                                            existing_keys=self._existing_tracks_map(),
                                        ),
                                        timeout=5.0,
                                    )
                                    lst = data["list"]
                                    seen_keys = {
                                        _norm_match_key(
                                            t.get("title", ""),
                                            " / ".join(a.get("name", "") for a in (t.get("artists") or []) if a.get("name")),
                                        )
                                        for t in lst
                                    }
                                    seen_titles = {_norm_title_only(str(t.get("title") or "")) for t in lst}
                                    added = 0
                                    for idx_ot, ot in enumerate(detail.get("tracks") or [], 1):
                                        if ot.get("in_library"):
                                            continue
                                        mk = _norm_match_key(ot.get("title", ""), ot.get("artist", ""))
                                        tk = _norm_title_only(str(ot.get("title") or ""))
                                        if mk in seen_keys or (tk and tk in seen_titles):
                                            continue
                                        seen_keys.add(mk)
                                        if tk:
                                            seen_titles.add(tk)
                                        lst.append(self._channel_track_to_v1(ot, album_prefix="在线 · ", sort_idx=len(lst) + 1))
                                        added += 1
                                    if added:
                                        data["total"] = max(int(data.get("total") or 0), int(detail.get("total") or 0), len(lst))
                                        log.info("MOBILE_V1 merge local artist tracks %s (%s) +%d tracks", artist_guid, aname, added)
                                        await _write_json_response(writer, 200, j)
                                        return
                    except Exception as exc:
                        log.warning("Local artist online track merge failed for %s: %s", artist_guid, exc)
                out_hdrs = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
                return

            if path.startswith("/music/api/v1/search/"):
                log.info("MOBILE_V1 passthrough search endpoint=%s query=%r", path, dict(query))

            # Default proxy pass-through
            fwd = _forward_headers(raw_headers)
            resp = await self.client.request(
                method,
                f"http://localhost{target}",
                headers=fwd,
                content=body if body else None,
            )
            out_hdrs = [
                (k, v)
                for k, v in resp.headers.multi_items()
                if k.lower() not in ("content-encoding", "content-length")
            ]
            if method == "POST" and resp.status_code == 200 and path in (
                "/music/api/v1/user/password-login",
                "/music/api/v1/user/auth-login",
            ):
                try:
                    lj = resp.json()
                    tok = str(((lj.get("data") or {}).get("userToken")) or "").strip() if lj.get("code") == 0 else ""
                    if tok and not any(k.lower() == "set-cookie" and "music-token=" in v for k, v in out_hdrs):
                        is_https = any(k.lower() == "x-forwarded-proto" and "https" in v.lower() for k, v in raw_headers)
                        sec_attr = "; Secure" if is_https else ""
                        out_hdrs.append((
                            "Set-Cookie",
                            f"music-token={quote(tok, safe='')}; Path=/; Max-Age=2592000; SameSite=Strict{sec_attr}",
                        ))
                except Exception:
                    pass
            elif method == "POST" and resp.status_code == 200 and path == "/music/api/v1/user/logout":
                out_hdrs.append(("Set-Cookie", "music-token=; Path=/; Max-Age=0; SameSite=Strict"))
            await _write_http_response(writer, resp.status_code, out_hdrs, resp.content)
        except _BodyTooLargeError:
            try:
                await _write_json_response(writer, 413, {"error": "请求内容过大"})
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            log.exception("Unhandled proxy error: %s", exc)
            try:
                await _write_json_response(writer, 502, {"error": "服务暂时异常，请稍后重试"})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_ext(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        query: dict[str, str],
        raw_headers: list[tuple[str, str]],
        body: bytes,
    ) -> None:
        m = method.upper()
        payload: dict = {}
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("expected JSON object")
            except (ValueError, UnicodeError):
                await _write_json_response(writer, 400, {"ok": False, "error": "请求内容不是有效的 JSON 对象"})
                return

        if path == "/music/api/ext/health" and m == "GET":
            warnings = await asyncio.to_thread(self.storage_health)
            try:
                await asyncio.wait_for(self.owntone.get_player(), timeout=2)
            except Exception:
                warnings.append("隔空播放暂不可用")
            await _write_json_response(writer, 200, {"ok": not warnings, "warnings": warnings})
            return

        if path == "/music/api/ext/airplay/events" and m == "GET":
            if self._ws_ready and query.get("since") == str(self._air_revision):
                try:
                    await asyncio.wait_for(self._air_changed.wait(), timeout=18)
                except asyncio.TimeoutError:
                    pass
            await _write_json_response(writer, 200, {"revision": self._air_revision, "ready": self._ws_ready})
            return

        if path == "/music/api/ext/overlay.js" and m in ("GET", "HEAD"):
            try:
                with open(OVERLAY_JS_PATH, "rb") as fh:
                    js = fh.read()
                await _write_http_response(
                    writer,
                    200,
                    [
                        ("Content-Type", "application/javascript; charset=utf-8"),
                        ("Cache-Control", "no-store"),
                        ("Cross-Origin-Resource-Policy", "same-origin"),
                    ],
                    b"" if m == "HEAD" else js,
                )
            except FileNotFoundError:
                await _write_json_response(writer, 404, {"error": "overlay.js missing"})
            return

        if path == "/music/api/ext/local-cover" and m in ("GET", "HEAD"):
            cid = (query.get("id") or "").strip()
            ctype_hint = (query.get("type") or "album").strip().lower()
            width = (query.get("w") or "400").strip()
            fpath = _resolve_local_cover(cid, preferred_type=ctype_hint, width=width)
            if not fpath:
                await _write_http_response(
                    writer,
                    404,
                    [
                        ("Content-Type", "text/plain; charset=utf-8"),
                        ("Cache-Control", "public, max-age=300"),
                        ("Cross-Origin-Resource-Policy", "same-origin"),
                    ],
                    b"",
                )
                return
            try:
                with open(fpath, "rb") as fh:
                    img_bytes = fh.read()
                mime = _sniff_image_ctype(img_bytes[:16])
                await _write_http_response(
                    writer,
                    200,
                    [
                        ("Content-Type", mime),
                        ("Cache-Control", "public, max-age=86400"),
                        ("Cross-Origin-Resource-Policy", "same-origin"),
                    ],
                    b"" if m == "HEAD" else img_bytes,
                )
            except OSError:
                await _write_http_response(writer, 404, [("Cross-Origin-Resource-Policy", "same-origin")], b"")
            return

        if path == "/music/api/ext/status" and m == "GET":
            idx = self.index_cache.get()
            owntone_ok = False
            outputs = []
            try:
                outputs = await self.owntone.get_outputs()
                owntone_ok = True
            except Exception:
                pass
            await _write_json_response(
                writer,
                200,
                {
                    "ok": True,
                    "trackCount": len(idx["tracks_list"]),
                    "libraryCount": len(idx["libraries"]),
                    "owntoneReady": owntone_ok,
                    "outputsCount": len(outputs),
                    "hasSession": bool(self._session_headers(raw_headers)),
                },
            )
            return

        # --- AirPlay 2 Multi-Room Control ---
        async def _airplay_outputs_snapshot() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            raw_outputs = await self.owntone.get_outputs()
            outputs: list[dict[str, Any]] = []
            for output in raw_outputs:
                name = output.get("name", "")
                if output.get("type") == "ALSA" or name == NATIVE_MAC_NAME:
                    continue
                if output.get("needs_auth_key", output.get("requires_auth")):
                    continue
                is_mac_bridge = name == MAC_BRIDGE_NAME and sum(o.get("name") == name for o in raw_outputs) == 1
                outputs.append({**output, "is_mac_bridge": is_mac_bridge,
                                "name": NATIVE_MAC_NAME if is_mac_bridge else name})
            outputs.sort(key=lambda output: output.get("name", ""))
            ext_sel = [output for output in outputs if output.get("selected")]
            return outputs, ext_sel

        if path == "/music/api/ext/airplay/state" and m == "GET":
            try:
                async with self.owntone_lock:
                    outputs, ext_sel = await _airplay_outputs_snapshot()
                    player = await self.owntone.get_player()
                    queue = await self.owntone.get_queue()
                sig = (
                    player.get("state"),
                    player.get("item_id"),
                    player.get("item_length_ms"),
                    queue.get("count"),
                    tuple(str(o.get("id")) for o in ext_sel),
                    self.airplay_now_playing.get("guid") or self.airplay_now_playing.get("tid"),
                )
                if sig != self._last_airplay_sig:
                    self._last_airplay_sig = sig
                    log.info(
                        "AIRPLAY_STATE state=%s item=%s prog=%s len=%s q=%s sel=%s np=%s",
                        player.get("state"),
                        player.get("item_id"),
                        player.get("item_progress_ms"),
                        player.get("item_length_ms"),
                        queue.get("count"),
                        [o.get("name") for o in ext_sel],
                        self.airplay_now_playing.get("title") or self.airplay_now_playing.get("guid") or "",
                    )
                await _write_json_response(
                    writer,
                    200,
                    {
                        "ok": True,
                        "mode": "airplay" if ext_sel else "local",
                        "externalSelectedCount": len(ext_sel),
                        "outputs": outputs,
                        "player": player,
                        "queue": queue,
                        "nowPlaying": self.airplay_now_playing,
                    },
                )
            except Exception as exc:
                await _write_json_response(
                    writer,
                    200,
                    {"ok": False, "mode": "local", "externalSelectedCount": 0, "error": str(exc), "outputs": [], "player": {}},
                )
            return

        if path == "/music/api/ext/airplay/outputs" and m == "POST":
            try:
                async with self.owntone_lock:
                    handoff_player = None
                    handoff_now_playing = None
                    if "outputs" in payload and isinstance(payload["outputs"], list):
                        ids = {str(x) for x in payload["outputs"]}
                        before, _ = await _airplay_outputs_snapshot()
                        desired = {str(o["id"]): o for o in before if str(o["id"]) in ids}
                        if ids != set(desired):
                            await _write_json_response(writer, 409, {"ok": False, "error": "有设备已离线，请重新选择"})
                            return
                        if not desired:
                            handoff_player = await self.owntone.get_player()
                            handoff_now_playing = self.airplay_now_playing
                            await self.owntone.release_to_local()
                            self.airplay_now_playing = {}
                        else:
                            if any(o["selected"] != (str(o["id"]) in desired) for o in before):
                                await self.owntone.set_selected_outputs(list(desired))
                            after, _ = await _airplay_outputs_snapshot()
                            if ids != {str(o["id"]) for o in after if o.get("selected")}:
                                previous_ids = [str(o["id"]) for o in before if o.get("selected")]
                                if previous_ids:
                                    await self.owntone.set_selected_outputs(previous_ids)
                                else:
                                    await self.owntone.release_to_local()
                                message = "有设备未能加入播放组，请检查设备连接"
                                await _write_json_response(writer, 409, {"ok": False, "error": message})
                                return
                            mac_volume = payload.get("mac_volume")
                            for o in after:
                                entry = desired.get(str(o["id"]))
                                if entry and o["selected"]:
                                    volume = entry["volume"]
                                    if o["is_mac_bridge"] and type(mac_volume) is int:
                                        volume = max(0, min(100, mac_volume))
                                    if o["volume"] != volume:
                                        await self.owntone.set_output(str(o["id"]), volume=volume)
                    elif "id" in payload:
                        outputs, _ = await _airplay_outputs_snapshot()
                        if not any(str(o["id"]) == str(payload["id"]) and ("volume" not in payload or o.get("selected")) for o in outputs):
                            await _write_json_response(writer, 409, {"ok": False, "error": "设备当前不可用"})
                            return
                        await self.owntone.set_output(
                            str(payload["id"]),
                            selected=payload.get("selected"),
                            volume=payload.get("volume"),
                            offset_ms=payload.get("offset_ms"),
                        )
                    outputs, ext_sel = await _airplay_outputs_snapshot()
                    if not ext_sel:
                        player = await self.owntone.get_player()
                        if player.get("state") != "stop" or any(o.get("selected") for o in outputs):
                            await self.owntone.release_to_local()
                            self.airplay_now_playing = {}
                            outputs, ext_sel = await _airplay_outputs_snapshot()
                await _write_json_response(
                    writer,
                    200,
                    {
                        "ok": True,
                        "mode": "airplay" if ext_sel else "local",
                        "externalSelectedCount": len(ext_sel),
                        "outputs": outputs,
                        "handoffPlayer": handoff_player,
                        "handoffNowPlaying": handoff_now_playing,
                    },
                )
            except Exception as exc:
                await _write_json_response(writer, 502, {"ok": False, "error": str(exc)})
            return

        if path in ("/music/api/ext/airplay/play", "/music/api/ext/airplay/play-local") and m == "POST":
            try:
                self.airplay_control_gen += 1
                play_gen = self.airplay_control_gen
                async with self.owntone_lock:
                    _, ext_sel = await _airplay_outputs_snapshot()
                    if not ext_sel:
                        await _write_json_response(
                            writer,
                            200,
                            {"ok": False, "mode": "local", "error": "未勾选外部隔空播放设备，默认使用当前设备播放"},
                        )
                        return

                # Resolve & pre-buffer outside owntone_lock so /airplay/state & /cmd pause never block
                pos_ms = int(payload.get("position_ms", 0) or 0)
                hint_title = str(payload.get("title") or "").strip()
                hint_artist = str(payload.get("artist") or "").strip()
                uris: list[str] = []
                now_playing = {}
                if payload.get("tid"):
                    tid = str(payload["tid"])
                    vguid = f"fnos-preview-{tid}"
                    resolved_local = await self._resolve_airplay_local_for_virtual(vguid, hint_title, hint_artist)
                    if resolved_local is not None:
                        uri, now_playing = resolved_local
                        uris = [uri]
                    else:
                        if get_cached_track(tid) is None and get_preview_meta(tid) is not None:
                            tid, meta = await self._resolve_virtual_track(vguid)
                            await ensure_stream_started(tid)
                        else:
                            _, meta = await ensure_stream_started(tid)
                        if not hint_title and meta.get("song_name"):
                            resolved_local = await self._resolve_airplay_local_for_virtual(
                                vguid, str(meta.get("song_name") or ""), str(meta.get("singers") or "")
                            )
                        if resolved_local is not None:
                            uri, now_playing = resolved_local
                            uris = [uri]
                        else:
                            uris = [f"http://{INTERNAL_HTTP_HOST}:{INTERNAL_HTTP_PORT}/music/api/ext/online/stream?tid={quote(tid, safe='')}"]
                            now_playing = {
                                "mode": "online",
                                "guid": vguid,
                                "tid": tid,
                                "title": meta.get("song_name", ""),
                                "artist": meta.get("singers", ""),
                                "album": meta.get("album", ""),
                                "cover_url": meta.get("cover_url", ""),
                            }
                elif payload.get("guid"):
                    guid = str(payload["guid"])
                    if guid.startswith(("fnos-ch-", "fnos-preview-")):
                        resolved_local = await self._resolve_airplay_local_for_virtual(guid, hint_title, hint_artist)
                        if resolved_local is not None:
                            uri, now_playing = resolved_local
                            uris = [uri]
                        else:
                            tid, meta = await self._resolve_virtual_track(guid)
                            await ensure_stream_started(tid)
                            uris = [f"http://{INTERNAL_HTTP_HOST}:{INTERNAL_HTTP_PORT}/music/api/ext/online/stream?tid={quote(tid, safe='')}"]
                            now_playing = {
                                "mode": "online",
                                "guid": guid,
                                "tid": tid,
                                "title": meta.get("song_name", ""),
                                "artist": meta.get("singers", ""),
                                "album": meta.get("album", ""),
                                "cover_url": meta.get("cover_url", ""),
                            }
                    else:
                        tr = self.index_cache.get_track_by_guid(guid)
                        if tr:
                            uris = [await self._airplay_local_uri(tr)]
                            now_playing = self._airplay_local_now_playing(tr, guid=guid)
                        else:
                            uris = [f"http://{INTERNAL_HTTP_HOST}:{INTERNAL_HTTP_PORT}/music/api/ext/local-stream?guid={quote(guid, safe='')}"]
                            now_playing = {
                                "mode": "local",
                                "guid": guid,
                                "title": payload.get("title", ""),
                                "artist": payload.get("artist", ""),
                            }
                elif isinstance(payload.get("queue_guids"), list):
                    prewarm_vguids: list[str] = []
                    online_seen = 0
                    for g in payload["queue_guids"][:100]:
                        gs = str(g)
                        if gs.startswith(("fnos-ch-", "fnos-preview-")):
                            resolved_local = await self._resolve_airplay_local_for_virtual(gs)
                            if resolved_local is not None:
                                uris.append(resolved_local[0])
                            elif online_seen < 2:
                                try:
                                    tid, _ = await self._resolve_virtual_track(gs)
                                    await ensure_stream_started(tid)
                                    uris.append(
                                        f"http://{INTERNAL_HTTP_HOST}:{INTERNAL_HTTP_PORT}/music/api/ext/online/stream?tid={quote(tid, safe='')}"
                                    )
                                    online_seen += 1
                                except Exception:
                                    pass
                            else:
                                prewarm_vguids.append(gs)
                        else:
                            tr = self.index_cache.get_track_by_guid(gs)
                            if tr:
                                uris.append(await self._airplay_local_uri(tr))
                    for pvg in prewarm_vguids[:6]:
                        self._schedule_prewarm(pvg)
                if not uris:
                    await _write_json_response(writer, 400, {"ok": False, "error": "没有可推送的音频"})
                    return

                async with self.owntone_lock:
                    _, ext_sel = await _airplay_outputs_snapshot()
                    if not ext_sel:
                        await _write_json_response(
                            writer,
                            200,
                            {"ok": False, "mode": "local", "error": "未勾选外部隔空播放设备，默认使用当前设备播放"},
                        )
                        return
                    if self.airplay_control_gen != play_gen:
                        player = await self.owntone.get_player()
                        outputs, _ = await _airplay_outputs_snapshot()
                        await _write_json_response(
                            writer,
                            200,
                            {
                                "ok": True,
                                "aborted": True,
                                "player": player,
                                "outputs": outputs,
                                "nowPlaying": self.airplay_now_playing,
                            },
                        )
                        return
                    try:
                        await self.owntone.play_uris(uris, clear=True, position_ms=pos_ms)
                    except Exception:
                        self.airplay_now_playing = {}
                        try:
                            await self.owntone.release_to_local()
                        except Exception:
                            log.exception("Unable to release failed AirPlay playback")
                        raise
                    player = await self.owntone.get_player()
                    outputs, selected = await _airplay_outputs_snapshot()
                    if not selected:
                        await self.owntone.release_to_local()
                        self.airplay_now_playing = {}
                        await _write_json_response(
                            writer, 409, {"ok": False, "error": "扬声器已断开，请重新选择"}
                        )
                        return
                    self.airplay_now_playing = now_playing
                    missing_mac = any(o["is_mac_bridge"] for o in ext_sel) and not any(
                        o["is_mac_bridge"] for o in selected
                    )
                log.info(
                    "AIRPLAY_PLAY target=%s uris=%s pos=%s -> state=%s item=%s prog=%s len=%s sel=%s",
                    payload.get("guid") or payload.get("tid") or "queue",
                    uris,
                    pos_ms,
                    player.get("state"),
                    player.get("item_id"),
                    player.get("item_progress_ms"),
                    player.get("item_length_ms"),
                    [o.get("name") for o in selected],
                )
                await _write_json_response(
                    writer,
                    200,
                    {
                        "ok": True,
                        "title": now_playing.get("title", ""),
                        "player": player,
                        "nowPlaying": now_playing,
                        "outputs": outputs,
                        "warning": "Mac 已退出播放组，可以在扬声器列表中重新加入" if missing_mac else None,
                    },
                )
            except Exception as exc:
                log.exception("AirPlay play failed")
                await _write_json_response(writer, 502, {"ok": False, "error": str(exc)})
            return

        if path == "/music/api/ext/airplay/cmd" and m == "POST":
            try:
                cmd = str(payload.get("cmd", "")).strip()
                val = payload.get("value")
                if cmd in ("pause", "stop"):
                    self.airplay_control_gen += 1
                async with self.owntone_lock:
                    if cmd == "seek":
                        current = await self.owntone.get_player()
                        # OwnTone's /seek also starts playback. Resume can seek explicitly.
                        if current.get("state") == "play" or payload.get("resume") is True:
                            await self.owntone.player_cmd("seek", {"position_ms": int(val or 0)})
                    elif cmd == "volume":
                        await self.owntone.player_cmd("volume", {"volume": max(0, min(100, int(val or 0)))})
                    elif cmd == "stop":
                        await self.owntone.release_to_local()
                        self.airplay_now_playing = {}
                    elif cmd in ("play", "pause", "next", "previous", "toggle"):
                        await self.owntone.player_cmd(cmd)
                        if cmd == "pause":
                            check_player = await self.owntone.get_player()
                            if check_player.get("state") == "play":
                                try:
                                    await asyncio.wait_for(self._air_changed.wait(), timeout=0.35)
                                except asyncio.TimeoutError:
                                    pass
                                if (await self.owntone.get_player()).get("state") == "play":
                                    await self.owntone.player_cmd("pause")
                    else:
                        await _write_json_response(writer, 400, {"ok": False, "error": f"unknown cmd {cmd}"})
                        return
                    player = await self.owntone.get_player()
                log.info(
                    "AIRPLAY_CMD cmd=%s val=%s -> state=%s item=%s prog=%s",
                    cmd,
                    val,
                    player.get("state"),
                    player.get("item_id"),
                    player.get("item_progress_ms"),
                )
                await _write_json_response(writer, 200, {"ok": True, "player": player})
            except Exception as exc:
                await _write_json_response(writer, 502, {"ok": False, "error": str(exc)})
            return

        # --- Local track direct stream for OwnTone ---
        if path == "/music/api/ext/local-stream" and m in ("GET", "HEAD"):
            guid = query.get("guid", "")
            tr = self.index_cache.get_track_by_guid(guid)
            if not tr or not os.path.isfile(tr["path"]):
                await _write_json_response(writer, 404, {"error": "track file not found"})
                return
            rng = next((v for k, v in raw_headers if k.lower() == "range"), "")
            log.info("LOCAL_STREAM %s guid=%s range=%s path=%s", m, guid, rng or "-", os.path.basename(tr["path"]))
            await _serve_file_range(writer, tr["path"], raw_headers, head_only=(m == "HEAD"))
            return

        # --- Online Music Search, Stream, Download ---
        if path == "/music/api/ext/online/search" and m == "GET":
            q = query.get("q", "").strip()
            src_raw = query.get("sources", "").strip()
            sources = [s.strip() for s in src_raw.split(",") if s.strip()] if src_raw else None
            prefer_orig = query.get("prefer_original", "") == "1"
            t_title = query.get("target_title", "").strip()
            t_artist = query.get("target_artist", "").strip()
            res = await asyncio.to_thread(
                search_online,
                q,
                sources,
                8.5,
                prefer_orig,
                t_title,
                t_artist,
                settle_after_match=1.2,
                accept_other_matches=True,
            )
            existing_map = self._existing_tracks_map()
            enriched = []
            for item in res.get("results") or []:
                ni = dict(item)
                hit = existing_map.get(_norm_match_key(ni.get("song_name", ""), ni.get("singers", "")))
                if not hit:
                    hit = self._find_existing_local_track(ni.get("song_name", ""), ni.get("singers", ""), "", False)
                ni["in_library"] = bool(hit and hit.get("guid"))
                ni["local_guid"] = str((hit or {}).get("guid") or "")
                ni["local_suffix"] = str((hit or {}).get("suffix") or "")
                enriched.append(ni)
            res["results"] = enriched
            await _write_json_response(writer, 200, {"ok": True, **res})
            return

        if path == "/music/api/ext/discover" and m == "GET":
            disc = await asyncio.to_thread(self.index_cache.get_discover_data)
            await _write_json_response(writer, 200, {"ok": True, **disc})
            return

        # --- Online Discovery Channels (Charts, New Songs, Playlist Square & COEP Image Proxy) ---
        if path == "/music/api/ext/img-proxy" and m in ("GET", "HEAD"):
            raw_u = query.get("u", "").strip()
            res = await fetch_proxied_image(raw_u) if raw_u else None
            if not res:
                await _write_http_response(
                    writer,
                    404,
                    [("Cross-Origin-Resource-Policy", "same-origin"), ("Cache-Control", "public, max-age=300")],
                    b"",
                )
                return
            img_bytes, mime = res
            await _write_http_response(
                writer,
                200,
                [
                    ("Content-Type", mime),
                    ("Cache-Control", "public, max-age=86400"),
                    ("Cross-Origin-Resource-Policy", "same-origin"),
                ],
                b"" if m == "HEAD" else img_bytes,
            )
            return

        if path == "/music/api/ext/channels/home" and m == "GET":
            try:
                home = await fetch_channels_home()
                await _write_json_response(writer, 200, {"ok": True, **home})
            except Exception as exc:
                await _write_json_response(writer, 503, {"ok": False, "error": f"在线频道加载超时: {exc}"})
            return

        if path == "/music/api/ext/channels/playlist" and m == "GET":
            src = query.get("source", "netease").strip().lower()
            pid = query.get("id", "").strip()
            try:
                limit = max(1, min(100, int(query.get("limit", "50") or "50")))
                if query.get("offset", "").strip():
                    offset = max(0, int(query.get("offset", "0")))
                else:
                    page = max(1, int(query.get("page", "1") or "1"))
                    offset = (page - 1) * limit
            except ValueError:
                await _write_json_response(writer, 400, {"ok": False, "error": "分页参数应为整数"})
                return
            if not pid:
                await _write_json_response(writer, 400, {"ok": False, "error": "missing id"})
                return
            try:
                detail = await fetch_playlist_detail(src, pid, limit=limit, offset=offset, existing_keys=self._existing_tracks_map())
                await _write_json_response(writer, 200, {"ok": True, **detail})
            except Exception as exc:
                await _write_json_response(writer, 503, {"ok": False, "error": str(exc) or "歌单加载超时，请重试"})
            return

        if path == "/music/api/ext/channels/artists" and m == "GET":
            region = query.get("region", "1").strip()
            try:
                items = await fetch_artists_by_region(region=region, limit=16)
                await _write_json_response(writer, 200, {"ok": True, "region": region, "items": items})
            except Exception as exc:
                await _write_json_response(writer, 503, {"ok": False, "error": f"热门歌手加载失败: {exc}"})
            return

        if path == "/music/api/ext/channels/artist" and m == "GET":
            aid = query.get("id", "").strip()
            name_hint = query.get("name", "").strip()
            cover_hint = query.get("cover", "").strip()
            try:
                limit = max(1, min(100, int(query.get("limit", "50") or "50")))
                if query.get("offset", "").strip():
                    offset = max(0, int(query.get("offset", "0")))
                else:
                    page = max(1, int(query.get("page", "1") or "1"))
                    offset = (page - 1) * limit
            except ValueError:
                await _write_json_response(writer, 400, {"ok": False, "error": "分页参数应为整数"})
                return
            if not aid and not name_hint:
                await _write_json_response(writer, 400, {"ok": False, "error": "missing artist id or name"})
                return
            try:
                existing_map = self._existing_tracks_map()
                if aid:
                    detail = await fetch_artist_detail(
                        aid, name_hint=name_hint, cover_hint=cover_hint, limit=limit, offset=offset, existing_keys=existing_map
                    )
                else:
                    detail = await fetch_artist_detail_by_name(
                        name_hint, cover_hint=cover_hint, limit=limit, offset=offset, existing_keys=existing_map
                    )
                await _write_json_response(writer, 200, {"ok": True, **detail})
            except Exception as exc:
                await _write_json_response(writer, 503, {"ok": False, "error": str(exc) or "歌手详情加载失败"})
            return

        if path == "/music/api/ext/channels/new-songs" and m == "GET":
            area = query.get("area", "0").strip()
            try:
                items = await fetch_new_songs(area=area, limit=18)
                await _write_json_response(writer, 200, {"ok": True, "area": area, "items": items})
            except Exception as exc:
                await _write_json_response(writer, 503, {"ok": False, "error": f"新歌频道加载失败: {exc}"})
            return

        if path == "/music/api/ext/channels/playlists" and m == "GET":
            cat = query.get("cat", "推荐").strip()
            try:
                items = await fetch_playlists_by_cat(cat=cat, limit=12)
                await _write_json_response(writer, 200, {"ok": True, "cat": cat, "items": items})
            except Exception as exc:
                await _write_json_response(writer, 503, {"ok": False, "error": f"歌单频道加载失败: {exc}"})
            return

        if path == "/music/api/ext/online/quick-resolve" and m == "POST":
            title = str(payload.get("title", "")).strip()
            artist = str(payload.get("artist", "")).strip()
            first_artist = re.split(r"[/,&、]", artist)[0].strip() if artist else ""
            q = f"{title} {first_artist}".strip()
            if not q:
                await _write_json_response(writer, 400, {"ok": False, "error": "missing title"})
                return
            res = await asyncio.to_thread(
                search_online, q, None, 9.0, True, title, first_artist
            )
            results = [it for it in res.get("results") or []
                       if _norm_title_only(it.get("song_name")) == _norm_title_only(title)
                       and same_credit(_norm_artist_tokens(artist), _norm_artist_tokens(it.get("singers")))
                       and (not payload.get("lossless") or it.get("is_lossless"))]
            await _write_json_response(
                writer,
                200,
                {"ok": True, "query": q, "best": results[0] if results else None, "results": results},
            )
            return

        if path == "/music/api/ext/online/compare" and m == "GET":
            guid = query.get("guid", "").strip()
            tr = self.index_cache.get_track_by_guid(guid)
            if not tr:
                await _write_json_response(writer, 404, {"ok": False, "error": "曲目未找到"})
                return
            origin_cache = await verify_tracks_origin_netease([tr])
            origin_info = origin_cache.get(guid) or {}
            orig_song = str(origin_info.get("original_song") or "").strip()
            orig_artists = [str(x) for x in (origin_info.get("original_artists") or []) if x]

            clean_t = base_song_title(orig_song or tr["title"])
            artists = " / ".join(orig_artists) or tr["artist_str"]
            default_artist = artists.split("/")[0].strip()
            if re.search(r"\bremix\b", tr["title"], re.I) and not orig_artists:
                credits = [name.strip() for name in artists.split("/") if name.strip()]
                suffix = tr["title"].lower().removeprefix(clean_t.lower())
                default_artist = next((name for name in credits if name.lower() not in suffix), default_artist)
            default_query = f"{clean_t} {default_artist}".strip()
            q = query.get("q", "").strip()[:160] or default_query
            async def within_budget(awaitable, default):
                try:
                    return await asyncio.wait_for(awaitable, 5.0)
                except (TimeoutError, httpx.HTTPError):
                    return default

            candidate_search = asyncio.to_thread(
                search_online, q, None, 10.0, True, clean_t, default_artist,
                settle_after_match=0.75, accept_other_matches=bool(query.get("q")),
            )
            similar, official_ref = [], {}
            if query.get("q"):
                cands = await candidate_search
            else:
                cands, similar, official_ref = await asyncio.gather(
                    candidate_search,
                    within_budget(asyncio.to_thread(find_similar_tracks, tr["title"], default_artist, tr["album"]), []),
                    within_budget(fetch_official_metadata(clean_t, default_artist), {}),
                )
            matches, other_matches = [], []
            for item in cands["results"]:
                if same_song(item["song_name"], clean_t):
                    matches.append(item)
                elif query.get("q"):
                    other_matches.append(item)
            await _write_json_response(
                writer,
                200,
                {
                    "ok": True,
                    "local": tr,
                    "origin_info": origin_info,
                    "search_query": q,
                    "default_query": default_query,
                    "official_ref": official_ref,
                    "candidates": matches,
                    "other_matches": other_matches,
                    "search_timed_out": any(error["error"] == "timeout" for error in cands["errors"]),
                    "similar": similar,
                },
            )
            return

        if path == "/music/api/ext/online/similar" and m == "GET":
            t_guid = query.get("guid", "").strip()
            t_title = query.get("title", "").strip()
            t_artist = query.get("artist", "").strip()
            t_album = query.get("album", "").strip()
            mode = (query.get("mode", "graph") or "graph").strip().lower()
            if t_guid and not t_guid.startswith(("fnos-ch-", "fnos-preview-")) and (not t_title or not t_artist):
                local_tr = self.index_cache.get_track_by_guid(t_guid)
                if local_tr:
                    t_title = t_title or str(local_tr.get("title") or "")
                    t_artist = t_artist or str(local_tr.get("artist_str") or "")
                    t_album = t_album or str(local_tr.get("album") or "")
            if not t_title:
                await _write_json_response(writer, 400, {"ok": False, "error": "缺少歌曲名称"})
                return
            excl_raw = query.get("exclude", "").strip()
            exclude_titles = [x.strip() for x in excl_raw.split(",") if x.strip()] if excl_raw else []
            try:
                if mode == "ai":
                    res = await asyncio.to_thread(
                        discover_similar_tracks_ai, t_title, t_artist, t_album, exclude_titles, 10
                    )
                else:
                    res = await asyncio.to_thread(
                        discover_similar_tracks_graph, t_title, t_artist, t_album, 16
                    )
            except Exception as exc:
                log.warning("SIMILAR_TRACKS mode=%s title=%r failed: %s", mode, t_title, exc)
                await _write_json_response(writer, 200, {"ok": False, "mode": mode, "error": str(exc), "results": []})
                return
            existing_map = self._existing_tracks_map()
            enriched = []
            for item in res.get("results") or []:
                ni = dict(item)
                hit = existing_map.get(_norm_match_key(ni.get("song_name", ""), ni.get("singers", "")))
                if not hit:
                    hit = self._find_existing_local_track(ni.get("song_name", ""), ni.get("singers", ""), "", False)
                ni["in_library"] = bool(hit and hit.get("guid"))
                ni["local_guid"] = str((hit or {}).get("guid") or "")
                ni["local_suffix"] = str((hit or {}).get("suffix") or "")
                enriched.append(ni)
            res["results"] = enriched
            await _write_json_response(writer, 200, {"ok": True, **res})
            return

        if path == "/music/api/ext/online/prewarm" and m == "POST":
            vguid = str(payload.get("guid") or "").strip()
            self._schedule_prewarm(vguid)
            await _write_json_response(writer, 200, {"ok": True})
            return

        if path == "/music/api/ext/online/stream" and m in ("GET", "HEAD"):
            tid = query.get("tid", "").strip()
            is_dl = (query.get("download") == "1")
            rng = next((v for k, v in raw_headers if k.lower() == "range"), "")
            log.info("ONLINE_STREAM %s tid=%s dl=%s range=%s", m, tid, is_dl, rng or "-")
            await self._serve_online_stream(writer, m, tid, raw_headers, is_dl=is_dl)
            return

        if path == "/music/api/ext/online/lyric" and m == "GET":
            tid = query.get("tid", "").strip()
            meta = get_cached_track(tid)
            await _write_json_response(
                writer,
                200,
                {"ok": bool(meta), "lyric": (meta or {}).get("_lyric", "")},
            )
            return

        if path == "/music/api/ext/online/cover" and m == "GET":
            tid = query.get("tid", "").strip()
            meta = get_cached_track(tid) or get_preview_meta(tid)
            cover_url = (meta or {}).get("cover_url", "")
            if not cover_url:
                await _write_json_response(writer, 404, {"error": "no cover"})
                return
            img_res = await fetch_proxied_image(cover_url) if is_allowed_img_url(cover_url) else None
            if img_res:
                img_bytes, ctype = img_res
                await _write_http_response(
                    writer,
                    200,
                    [
                        ("Content-Type", ctype),
                        ("Cache-Control", "public, max-age=3600"),
                        ("Cross-Origin-Resource-Policy", "same-origin"),
                    ],
                    img_bytes,
                )
                return
            await _write_json_response(writer, 404, {"error": "cover fetch failed"})
            return

        if path == "/music/api/ext/dirs" and m == "GET":
            user = await self._request_user(raw_headers)
            if not user or user.get("role") != "admin":
                await _write_json_response(writer, 403, {"ok": False, "error": "需要音乐管理员权限"})
                return
            libs = self.index_cache.get_libraries()
            roots = [l["path"] for l in libs if l.get("path")] or [DEFAULT_MUSIC_ROOT]
            data = await asyncio.to_thread(list_music_dirs, roots)
            await _write_json_response(writer, 200, {"ok": True, **data})
            return

        if path == "/music/api/ext/dirs/create" and m == "POST":
            try:
                created = ensure_music_dir(
                    str(payload.get("parent_dir") or DEFAULT_MUSIC_ROOT),
                    str(payload.get("name") or ""),
                )
                await _write_json_response(writer, 200, {"ok": True, "path": created})
            except Exception as exc:
                await _write_json_response(writer, 400, {"ok": False, "error": str(exc)})
            return

        if path == "/music/api/ext/online/select-version" and m == "POST":
            vguid = str(payload.get("vguid") or "").strip()
            tid = str(payload.get("tid") or "").strip()
            if not vguid or not vguid.startswith(("fnos-ch-", "fnos-preview-")):
                await _write_json_response(writer, 400, {"ok": False, "error": "仅支持在线虚拟曲目切换版本"})
                return
            item = get_cached_track(tid) if tid else None
            if not item:
                await _write_json_response(writer, 404, {"ok": False, "error": "该版本缓存已过期，请重新打开版本列表选择"})
                return
            self.virtual_pinned.pop(vguid, None)
            self.virtual_pinned[vguid] = {"tid": tid, "item": dict(item), "ts": time.monotonic()}
            self.virtual_resolved.pop(vguid, None)
            self.virtual_resolved[vguid] = tid
            self.virtual_lyrics.pop(vguid, None)
            self._prune_virtual_maps()
            await _write_json_response(
                writer,
                200,
                {
                    "ok": True,
                    "vguid": vguid,
                    "tid": tid,
                    "song_name": item.get("song_name", ""),
                    "singers": item.get("singers", ""),
                    "album": item.get("album", ""),
                    "ext": item.get("ext", ""),
                    "source_label": item.get("source_label", ""),
                },
            )
            return

        if path == "/music/api/ext/online/download" and m == "POST":
            try:
                vguid = str(payload.get("vguid") or payload.get("guid") or "").strip()
                tid = str(payload.get("tid", "")).strip()
                exact_tid = bool(payload.get("exact_tid"))
                target_dir = str(payload.get("target_dir") or self._default_download_root()).strip()
                new_subdir = str(payload.get("new_subdir") or "").strip()
                custom_name = str(payload.get("custom_name") or "").strip()
                if vguid.startswith(("fnos-ch-", "fnos-preview-")) and not (exact_tid and tid):
                    res = await self._ensure_virtual_track_downloaded(
                        vguid, raw_headers, target_dir=target_dir, new_subdir=new_subdir, custom_name=custom_name
                    )
                    await _write_json_response(writer, 200, res)
                    return
                ensure_music_dir(target_dir, new_subdir)
                lyric_override = (
                    await self._safe_fetch_virtual_lyric(vguid)
                    if vguid.startswith(("fnos-ch-", "fnos-preview-"))
                    else ""
                )
                staged = await stage_online_download(tid, lyric_override=lyric_override)
                if payload.get("requireLossless"):
                    from mutagen import File as detect_audio
                    media = await asyncio.to_thread(detect_audio, staged["cached_path"])
                    if type(media).__name__ not in ("FLAC", "MonkeysAudio") and not (
                        type(media).__name__ == "MP4" and getattr(media.info, "codec", "") == "alac"
                    ) and not (type(media).__name__ == "WAVE" and getattr(media.info, "audio_format", None) in (1, 3)):
                        raise ValueError("无法确认无损格式，请手动选择版本")
                async with self.library_write_lock:
                    res = await publish_staged_download(staged, target_dir, new_subdir, custom_name)
                audio_path = str(res.get("audio_path") or "")
                res_title = str(res.get("title") or "")
                res_artist = str(res.get("artist") or "")
                indexed_track, scan_res = await self._wait_and_rescan_published_track(
                    res_title, res_artist, audio_path, raw_headers, rescan_wait_steps=20
                )
                await _write_json_response(
                    writer,
                    200,
                    {
                        **res,
                        "scan": scan_res,
                        "guid": (indexed_track or {}).get("guid", ""),
                        "indexed": bool(indexed_track and indexed_track.get("guid")),
                    },
                )
            except Exception as exc:
                log.exception("Online download failed")
                await _write_json_response(writer, 500, {"ok": False, "error": str(exc)})
            return

        # --- Library Quality Map, Audit & Enrichment ---
        if path == "/music/api/ext/library/quality-map" and m == "GET":
            data = self.index_cache.get()
            qmap = {
                g: {
                    "suffix": t["suffix"],
                    "sr": t["sample_rate"],
                    "bd": t["bit_depth"],
                    "br": t["bitrate"],
                    "hires": t["is_hires"],
                    "lossless": t["is_lossless"],
                    "lyric": t["has_lyric"],
                    "cover": t["has_cover"],
                }
                for g, t in data["tracks_by_guid"].items()
            }
            await _write_json_response(writer, 200, {"ok": True, "map": qmap})
            return

        if path == "/music/api/ext/library/audit" and m == "GET":
            user = await self._request_user(raw_headers)
            if not user or user.get("role") != "admin":
                await _write_json_response(writer, 403, {"ok": False, "error": "需要音乐管理员权限"})
                return
            # Verify official originCoverType for any uncached Live/flagged candidates (persisted on disk)
            idx_data = self.index_cache.get()
            cand_re = re.compile(r"(Live|演唱会|现场|Taylor|苏打绿|鱼丁糸|Remaster|Remix|Cover|翻唱|Anniversary|伴奏|Karaoke)", re.I)
            check_list = [
                t for t in idx_data.get("tracks_list", [])
                if cand_re.search(f"{t.get('title','')} {t.get('album','')} {t.get('file_name','')}")
            ]
            if check_list:
                await verify_tracks_origin_netease(check_list, force=(query.get("refresh") == "1"))
            audit = await asyncio.to_thread(self.index_cache.audit_library)
            await _write_json_response(writer, 200, {"ok": True, **audit})
            return

        if path == "/music/api/ext/library/scan-upgrades" and m == "GET":
            idx_data = self.index_cache.get()
            res = await asyncio.to_thread(scan_library_upgrades, idx_data.get("tracks_list", []))
            await _write_json_response(writer, 200, {"ok": True, **res})
            return

        if path == "/music/api/ext/library/upgrade-job" and m in ("GET", "POST"):
            if m == "POST":
                if self.upgrade_task is not None and not self.upgrade_task.done():
                    await _write_json_response(writer, 409, {"ok": False, "error": "已有升级任务正在处理"})
                    return
                requested = payload.get("items")
                if not isinstance(requested, list) or not 0 < len(requested) <= 2000:
                    await _write_json_response(writer, 400, {"ok": False, "error": "请选择要升级的曲目"})
                    return
                items = {}
                for entry in requested:
                    if not isinstance(entry, dict):
                        continue
                    guid = str(entry.get("guid", ""))
                    cover, lyric = entry.get("cover") is True, entry.get("lyric") is True
                    if _HEX_GUID_RE.fullmatch(guid) and (cover or lyric):
                        items[guid] = {"guid": guid, "cover": cover, "lyric": lyric}
                if not items:
                    await _write_json_response(writer, 400, {"ok": False, "error": "没有可升级的曲目"})
                    return
                self.upgrade_job = {
                    "id": os.urandom(8).hex(), "phase": "upgrading",
                    "total": len(items), "done": 0, "complete": 0,
                    "current": next(iter(items)), "scan": None, "results": [],
                }
                _save_upgrade_job(self.upgrade_job)
                self.upgrade_task = asyncio.create_task(self._run_upgrade_job(
                    self.upgrade_job, list(items.values()), self._session_headers(raw_headers)
                ))
            await _write_json_response(writer, 200, {"ok": True, "job": self.upgrade_job})
            return

        if path == "/music/api/ext/library/enrich" and m == "POST":
            guid = str(payload.get("guid", "")).strip()
            tr = self.index_cache.get_track_by_guid(guid)
            if not tr:
                await _write_json_response(writer, 404, {"ok": False, "error": "曲目未找到"})
                return
            if guid in self._active_file_guids:
                await _write_json_response(writer, 409, {"ok": False, "error": "该曲目正在处理中，请稍后重试"})
                return
            self._active_file_guids.add(guid)
            try:
                res = await enrich_local_track(
                    tr["path"],
                    tr["title"],
                    tr["artist_str"],
                    need_lyric=bool(payload.get("need_lyric", True)),
                    need_cover=bool(payload.get("need_cover", True)),
                    force_lyric=bool(payload.get("force_lyric", False)),
                    force_cover=bool(payload.get("force_cover", False)),
                    album=str(tr.get("album") or ""),
                    write_lock=self.library_write_lock,
                )
            finally:
                self._active_file_guids.discard(guid)
            if (res.get("wrote_cover") or res.get("wrote_lyric")):
                res["scan"] = await self.trigger_library_rescan(raw_headers)
            await _write_json_response(writer, 200, res)
            return

        if path == "/music/api/ext/library/scan" and m == "POST":
            res = await self.trigger_library_rescan(raw_headers, force=True)
            await _write_json_response(writer, 200, res)
            return

        if path == "/music/api/ext/library/version-mark" and m == "POST":
            guid = str(payload.get("guid", "")).strip()
            mark = str(payload.get("mark", "auto")).strip()
            if not guid or mark not in ("verified", "ignored", "flagged", "auto"):
                await _write_json_response(writer, 400, {"ok": False, "error": "参数错误"})
                return
            await asyncio.to_thread(save_version_mark, guid, mark)
            await _write_json_response(writer, 200, {"ok": True, "guid": guid, "mark": mark})
            return

        if path == "/music/api/ext/library/replace" and m == "POST":
            try:
                old_guid = str(payload.get("old_guid", "")).strip()
                tid = str(payload.get("tid", "")).strip()
                target_dir = str(payload.get("target_dir") or "").strip()
                permanent = payload.get("permanent") is True and payload.get("confirmPermanent") == old_guid
                tr = self.index_cache.get_track_by_guid(old_guid)
                if not tr:
                    await _write_json_response(writer, 404, {"ok": False, "error": "未找到要替换的本地曲目"})
                    return
                candidate = get_cached_track(tid)
                official_title = (load_origin_cache().get(old_guid) or {}).get("original_song")
                if not candidate or not same_song(candidate["song_name"], official_title or tr["title"]):
                    await _write_json_response(writer, 400, {"ok": False, "error": "候选歌名与原曲不一致，无法替换"})
                    return
                if old_guid in self._active_file_guids:
                    await _write_json_response(writer, 409, {"ok": False, "error": "该曲目正在升级或修改中，请稍后重试"})
                    return
                self._active_file_guids.add(old_guid)
                try:
                    res = await replace_local_track(
                        tr["path"], tid, target_dir, permanent=permanent, write_lock=self.library_write_lock
                    )
                finally:
                    self._active_file_guids.discard(old_guid)
                scan_res = await self.trigger_library_rescan(raw_headers)
                new_path = res.get("new_audio_path", "")
                indexed = False
                if scan_res["ok"]:
                    for _ in range(8):
                        await asyncio.sleep(0.5)
                        await asyncio.to_thread(self.index_cache.get, force=True)
                        indexed = bool(new_path and self.index_cache.get_track_by_path(new_path))
                        if indexed:
                            break
                await _write_json_response(writer, 200, {**res, "scan": scan_res, "indexed": indexed})
            except Exception as exc:
                log.exception("Replace local track failed")
                await _write_json_response(writer, 500, {"ok": False, "error": str(exc)})
            return

        if path == "/music/api/ext/library/delete" and m == "POST":
            try:
                guid = str(payload.get("guid", "")).strip()
                permanent = False  # Ordinary delete always uses the system trash.
                tr = self.index_cache.get_track_by_guid(guid)
                if not tr:
                    await _write_json_response(writer, 404, {"ok": False, "error": "未找到本地曲目"})
                    return
                if guid in self._active_file_guids:
                    await _write_json_response(writer, 409, {"ok": False, "error": "该曲目正在升级或修改中，请稍后重试"})
                    return
                self._active_file_guids.add(guid)
                try:
                    async with self.library_write_lock:
                        res = await asyncio.to_thread(delete_local_track_files, tr["path"], permanent=permanent)
                finally:
                    self._active_file_guids.discard(guid)
                scan_res = await self.trigger_library_rescan(raw_headers)
                for _ in range(4):
                    await asyncio.sleep(0.4)
                    self.index_cache.get(force=True)
                    if not self.index_cache.get_track_by_guid(guid):
                        break
                await _write_json_response(writer, 200, {**res, "scan": scan_res})
            except Exception as exc:
                log.exception("Delete local track failed")
                await _write_json_response(writer, 500, {"ok": False, "error": str(exc)})
            return

        await _write_json_response(writer, 404, {"error": f"Unknown ext endpoint: {path}"})


def _sock_alive(sock_path: str) -> bool:
    import socket

    if not os.path.exists(sock_path):
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.5)
    try:
        s.connect(sock_path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def _claim_upstream_socket() -> None:
    if _sock_alive(UPSTREAM_SOCK):
        return
    for _ in range(50):
        if _sock_alive(LISTEN_SOCK):
            os.replace(LISTEN_SOCK, UPSTREAM_SOCK)
            log.info("Moved original socket %s -> %s", LISTEN_SOCK, UPSTREAM_SOCK)
            return
        time.sleep(0.2)
    raise RuntimeError(f"Upstream socket {LISTEN_SOCK} not ready")


def _restore_upstream_socket() -> None:
    try:
        if os.path.exists(UPSTREAM_SOCK) and _sock_alive(UPSTREAM_SOCK):
            os.replace(UPSTREAM_SOCK, LISTEN_SOCK)
            log.info("Restored original socket %s -> %s", UPSTREAM_SOCK, LISTEN_SOCK)
    except Exception as exc:
        log.warning("Failed restoring original socket: %s", exc)


async def run_server() -> None:
    index_cache = MusicIndexCache()
    index_cache.get(force=True)
    _claim_upstream_socket()
    if os.path.exists(LISTEN_SOCK):
        os.unlink(LISTEN_SOCK)

    app = MusicProxyApp(index_cache)
    unix_server = await asyncio.start_unix_server(app.handle_client, path=LISTEN_SOCK)
    os.chmod(LISTEN_SOCK, 0o666)
    my_ino = os.stat(LISTEN_SOCK).st_ino

    tcp_server = await asyncio.start_server(
        app.handle_internal_stream, host=INTERNAL_HTTP_HOST, port=INTERNAL_HTTP_PORT
    )
    log.info(
        "Listening on %s (ino=%d) and http://%s:%d -> upstream %s",
        LISTEN_SOCK,
        my_ino,
        INTERNAL_HTTP_HOST,
        INTERNAL_HTTP_PORT,
        UPSTREAM_SOCK,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    async def _watchdog() -> None:
        while not stop_event.is_set():
            await asyncio.sleep(5.0)
            try:
                cur_ino = os.stat(LISTEN_SOCK).st_ino if os.path.exists(LISTEN_SOCK) else -1
                if cur_ino != my_ino and _sock_alive(LISTEN_SOCK):
                    log.warning("Detected upstream trim-music restart; reclaiming %s", LISTEN_SOCK)
                    os.replace(LISTEN_SOCK, UPSTREAM_SOCK)
                    break
            except Exception as exc:
                log.warning("Watchdog check failed: %s", exc)
        if not stop_event.is_set():
            stop_event.set()

    async def _prewarm() -> None:
        try:
            await asyncio.to_thread(prune_stream_cache)
            await asyncio.to_thread(_prune_img_cache)
        except Exception as exc:
            log.warning("Stream/image cache prune skipped: %s", exc)
        try:
            await prewarm_online_resolver()
        except Exception as exc:
            log.warning("Online resolver pre-warm skipped: %s", exc)
        while not stop_event.is_set():
            try:
                await fetch_channels_home()
            except Exception as exc:
                log.warning("Channels pre-warm skipped: %s", exc)
            await asyncio.sleep(60)

    notifications = asyncio.create_task(app.watch_outputs())
    wd_task = asyncio.create_task(_watchdog())
    warm_task = asyncio.create_task(_prewarm())
    try:
        async with unix_server, tcp_server:
            await stop_event.wait()
    finally:
        notifications.cancel()
        await asyncio.gather(notifications, return_exceptions=True)
        wd_task.cancel()
        warm_task.cancel()
        unix_server.close()
        tcp_server.close()
        await unix_server.wait_closed()
        await tcp_server.wait_closed()
        flush_preview_meta_cache()
        await close_shared_client()
        await app.close()
        _restore_upstream_socket()


if __name__ == "__main__":
    asyncio.run(run_server())
