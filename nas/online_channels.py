"""Live online music discovery channels (NetEase Cloud Music + Apple Music RSS).

Provides real-time charts (排行榜), new-song cover walls (新歌速递),
online artist charts (热门歌手 · 华语/欧美/日本/韩国), and curated
playlist square (歌单广场), with connection pooling, retry/fallback,
and in-memory TTL caching.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
from opencc import OpenCC

_T2S = OpenCC("t2s")

log = logging.getLogger("online_channels")

_NETEASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
}

_APPLE_HEADERS = {
    "User-Agent": _NETEASE_HEADERS["User-Agent"],
}

IMG_CACHE_DIR = os.environ.get("FNOS_MUSIC_IMG_CACHE", "/var/lib/fnos-music-ext/img_cache")

_APPLE_CACHE_DIR = Path(IMG_CACHE_DIR).parent / "apple_charts"

ALLOWED_IMG_SUFFIXES = (
    ".music.126.net",
    ".mzstatic.com",
    ".kuwo.cn",
    ".kugou.com",
    ".gtimg.cn",
    ".y.qq.com",
)

NETEASE_FEATURED_CHARTS: list[dict[str, Any]] = [
    {"source": "netease", "id": "19723756", "name": "飙升榜", "subtitle": "每天更新 · 热度飙升"},
    {"source": "netease", "id": "3778678", "name": "热歌榜", "subtitle": "每天更新 · 全网热播"},
    {"source": "netease", "id": "3779629", "name": "新歌榜", "subtitle": "每天更新 · 每日新声"},
]

NETEASE_MORE_CHARTS: list[dict[str, Any]] = [
    {"source": "netease", "id": "2809513713", "name": "欧美热歌榜", "subtitle": "每周四更新"},
    {"source": "netease", "id": "5059644681", "name": "日语榜", "subtitle": "每周二更新"},
    {"source": "netease", "id": "71385702", "name": "ACG 音乐榜", "subtitle": "每周四更新"},
    {"source": "netease", "id": "2884035", "name": "原创榜", "subtitle": "每周四更新"},
    {"source": "netease", "id": "1978921795", "name": "电音榜", "subtitle": "每周五更新"},
    {"source": "netease", "id": "991319590", "name": "中文说唱榜", "subtitle": "每周五更新"},
    {"source": "netease", "id": "5059633707", "name": "摇滚榜", "subtitle": "每周五更新"},
    {"source": "netease", "id": "5059661515", "name": "民谣榜", "subtitle": "每周五更新"},
]

APPLE_CHARTS: list[dict[str, Any]] = [
    {"source": "apple", "id": "cn", "name": "Apple Music 华语热歌", "subtitle": "Apple 官方实时榜单"},
    {"source": "apple", "id": "us", "name": "Apple Music 欧美热歌", "subtitle": "Apple US Top Songs"},
    {"source": "apple", "id": "jp", "name": "Apple Music 日本热歌", "subtitle": "Apple JP Top Songs"},
]

NEW_SONG_AREAS: list[dict[str, str]] = [
    {"id": "0", "label": "全部"},
    {"id": "7", "label": "华语"},
    {"id": "96", "label": "欧美"},
    {"id": "8", "label": "日语"},
    {"id": "16", "label": "韩语"},
]

ARTIST_REGIONS: list[dict[str, str]] = [
    {"id": "1", "label": "华语"},
    {"id": "2", "label": "欧美"},
    {"id": "4", "label": "日本"},
    {"id": "3", "label": "韩国"},
]

PLAYLIST_CATS: list[str] = [
    "推荐",
    "华语",
    "欧美",
    "日语",
    "ACG",
    "流行",
    "摇滚",
    "民谣",
    "电子",
    "影视原声",
    "轻音乐",
    "怀旧",
]

_TTL_CACHE: dict[str, tuple[float, Any]] = {}
_TTL_CACHE_MAX = 400
_CACHE_TTL_SEC = 900.0
_VIRTUAL_TRACKS: dict[str, dict[str, Any]] = {}
_VIRTUAL_TRACKS_MAX = 5000
_VIRTUAL_TRACKS_FILE = Path(IMG_CACHE_DIR).parent / "virtual_tracks.json"
_VT_LOCK = threading.Lock()
_VT_FLUSH_TIMER: threading.Timer | None = None
_VT_DIRTY = False


def _load_virtual_tracks() -> None:
    try:
        if not _VIRTUAL_TRACKS_FILE.is_file():
            return
        data = json.loads(_VIRTUAL_TRACKS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            items = list(data.items())[-_VIRTUAL_TRACKS_MAX:]
            for k, v in items:
                if isinstance(k, str) and isinstance(v, dict):
                    _VIRTUAL_TRACKS[k] = v
    except Exception:
        log.warning("Failed to load virtual_tracks cache", exc_info=True)


def flush_virtual_tracks() -> None:
    global _VT_FLUSH_TIMER, _VT_DIRTY
    with _VT_LOCK:
        if _VT_FLUSH_TIMER is not None:
            _VT_FLUSH_TIMER.cancel()
            _VT_FLUSH_TIMER = None
        if not _VT_DIRTY:
            return
        snap = dict(list(_VIRTUAL_TRACKS.items())[-_VIRTUAL_TRACKS_MAX:])
        _VT_DIRTY = False
    try:
        _VIRTUAL_TRACKS_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile("w", encoding="utf-8", dir=_VIRTUAL_TRACKS_FILE.parent, delete=False) as fh:
            tmp = Path(fh.name)
            json.dump(snap, fh, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        tmp.replace(_VIRTUAL_TRACKS_FILE)
    except Exception:
        log.warning("Failed to flush virtual_tracks cache", exc_info=True)


def _schedule_vt_flush() -> None:
    global _VT_FLUSH_TIMER, _VT_DIRTY
    with _VT_LOCK:
        _VT_DIRTY = True
        if _VT_FLUSH_TIMER is not None and _VT_FLUSH_TIMER.is_alive():
            return
        t = threading.Timer(1.5, flush_virtual_tracks)
        t.daemon = True
        t.start()
        _VT_FLUSH_TIMER = t


_load_virtual_tracks()
_ONLINE_ARTISTS: dict[str, dict[str, Any]] = {}
_ONLINE_ARTISTS_MAX = 500
_ONLINE_ARTIST_NAMES: dict[str, str] = {}
_ONLINE_ALBUMS: dict[str, dict[str, Any]] = {}
_ONLINE_ALBUM_QUERIES: dict[str, tuple[str, str]] = {}
_ONLINE_QUERY_MAX = 1000
_VIRTUAL_PLAYLIST_COVERS: dict[str, str] = {}
_ONLINE_ENTITIES_FILE = Path(IMG_CACHE_DIR).parent / "online_entities.json"
_OE_LOCK = threading.Lock()
_OE_FLUSH_TIMER: threading.Timer | None = None
_OE_DIRTY = False


def _load_online_entities() -> None:
    try:
        if not _ONLINE_ENTITIES_FILE.is_file():
            return
        data = json.loads(_ONLINE_ENTITIES_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        anames = data.get("artist_names")
        if isinstance(anames, dict):
            for k, v in list(anames.items())[-_ONLINE_QUERY_MAX:]:
                if isinstance(k, str) and isinstance(v, str) and v:
                    _ONLINE_ARTIST_NAMES[k] = v
        aqueries = data.get("album_queries")
        if isinstance(aqueries, dict):
            for k, v in list(aqueries.items())[-_ONLINE_QUERY_MAX:]:
                if isinstance(k, str) and isinstance(v, (list, tuple)) and len(v) == 2 and v[0]:
                    _ONLINE_ALBUM_QUERIES[k] = (str(v[0]), str(v[1] or ""))
    except Exception:
        log.warning("Failed to load online_entities cache", exc_info=True)


def flush_online_entities() -> None:
    global _OE_FLUSH_TIMER, _OE_DIRTY
    with _OE_LOCK:
        if _OE_FLUSH_TIMER is not None:
            _OE_FLUSH_TIMER.cancel()
            _OE_FLUSH_TIMER = None
        if not _OE_DIRTY:
            return
        snap = {
            "artist_names": dict(list(_ONLINE_ARTIST_NAMES.items())[-_ONLINE_QUERY_MAX:]),
            "album_queries": {k: [v[0], v[1]] for k, v in list(_ONLINE_ALBUM_QUERIES.items())[-_ONLINE_QUERY_MAX:]},
        }
        _OE_DIRTY = False
    try:
        _ONLINE_ENTITIES_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile("w", encoding="utf-8", dir=_ONLINE_ENTITIES_FILE.parent, delete=False) as fh:
            tmp = Path(fh.name)
            json.dump(snap, fh, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        tmp.replace(_ONLINE_ENTITIES_FILE)
    except Exception:
        log.warning("Failed to flush online_entities cache", exc_info=True)


def _schedule_oe_flush() -> None:
    global _OE_FLUSH_TIMER, _OE_DIRTY
    with _OE_LOCK:
        _OE_DIRTY = True
        if _OE_FLUSH_TIMER is not None and _OE_FLUSH_TIMER.is_alive():
            return
        t = threading.Timer(1.5, flush_online_entities)
        t.daemon = True
        t.start()
        _OE_FLUSH_TIMER = t


_load_online_entities()
_apple_chart_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_APPLE_MEMORY_MAX_AGE_SEC = 6 * 3600.0
_apple_chart_requests: dict[str, asyncio.Task] = {}
_SHARED_CLIENT: httpx.AsyncClient | None = None
_IMG_CACHE_MAX_FILES = 500
_IMG_CACHE_MAX_BYTES = 150 * 1024 * 1024
_IMG_CACHE_MAX_AGE_SEC = 30 * 86400
_IMG_CACHE_PRUNE_INTERVAL = 300.0
_IMG_CACHE_LAST_PRUNE = 0.0
_IMG_CACHE_PRUNE_LOCK = threading.Lock()

_MORE_CHART_SLUGS: dict[str, tuple[str, str]] = {
    "2809513713": ("ne-euro", "在线 · 网易云欧美热歌榜"),
    "5059644681": ("ne-jp", "在线 · 网易云日语榜"),
    "71385702": ("ne-acg", "在线 · 网易云 ACG 音乐榜"),
    "2884035": ("ne-orig", "在线 · 网易云原创榜"),
    "1978921795": ("ne-edm", "在线 · 网易云电音榜"),
    "991319590": ("ne-rap", "在线 · 网易云中文说唱榜"),
    "5059633707": ("ne-rock", "在线 · 网易云摇滚榜"),
    "5059661515": ("ne-folk", "在线 · 网易云民谣榜"),
}

_APPLE_CHART_SLUGS: dict[str, tuple[str, str]] = {
    "cn": ("apple-cn", "在线 · Apple 华语热歌"),
    "us": ("apple-us", "在线 · Apple 欧美热歌"),
    "jp": ("apple-jp", "在线 · Apple 日本热歌"),
}

VIRTUAL_PLAYLISTS: dict[str, dict[str, str]] = {
    "fnos-pl-ne-hot": {
        "guid": "fnos-pl-ne-hot",
        "cover_id": "fnos_pl_ne_hot",
        "name": "在线 · 网易云热歌榜",
        "source": "netease",
        "pid": "3778678",
    },
    "fnos-pl-ne-soar": {
        "guid": "fnos-pl-ne-soar",
        "cover_id": "fnos_pl_ne_soar",
        "name": "在线 · 网易云飙升榜",
        "source": "netease",
        "pid": "19723756",
    },
    "fnos-pl-ne-new": {
        "guid": "fnos-pl-ne-new",
        "cover_id": "fnos_pl_ne_new",
        "name": "在线 · 网易云新歌榜",
        "source": "netease",
        "pid": "3779629",
    },
    "fnos-pl-apple-cn": {
        "guid": "fnos-pl-apple-cn",
        "cover_id": "fnos_pl_apple_cn",
        "name": "在线 · Apple 华语热歌",
        "source": "apple",
        "pid": "cn",
    },
    **{
        f"fnos-pl-{slug}": {
            "guid": f"fnos-pl-{slug}",
            "cover_id": f"fnos_pl_{slug.replace('-', '_')}",
            "name": name,
            "source": "apple",
            "pid": cid,
        }
        for cid, (slug, name) in _APPLE_CHART_SLUGS.items()
        if cid != "cn"
    },
    **{
        f"fnos-pl-{slug}": {
            "guid": f"fnos-pl-{slug}",
            "cover_id": f"fnos_pl_{slug.replace('-', '_')}",
            "name": name,
            "source": "netease",
            "pid": cfg["id"],
        }
        for cfg in NETEASE_MORE_CHARTS
        for slug, name in [_MORE_CHART_SLUGS[cfg["id"]]]
    },
}

_SOURCE_PID_TO_COVER_ID: dict[tuple[str, str], str] = {
    (pl["source"], pl["pid"]): pl["cover_id"] for pl in VIRTUAL_PLAYLISTS.values()
}


def register_virtual_track(vguid: str, info: dict[str, Any]) -> None:
    _VIRTUAL_TRACKS.pop(vguid, None)
    _VIRTUAL_TRACKS[vguid] = info
    if len(_VIRTUAL_TRACKS) > _VIRTUAL_TRACKS_MAX:
        overflow = len(_VIRTUAL_TRACKS) - _VIRTUAL_TRACKS_MAX
        for k in list(_VIRTUAL_TRACKS.keys())[:overflow]:
            _VIRTUAL_TRACKS.pop(k, None)
    _schedule_vt_flush()


def get_virtual_track(vguid: str) -> dict[str, Any] | None:
    item = _VIRTUAL_TRACKS.pop(vguid, None)
    if item is not None:
        _VIRTUAL_TRACKS[vguid] = item
    return item


def register_online_artist(artist_id: str, info: dict[str, Any]) -> None:
    aguid = f"fnos-oa-{artist_id}"
    _ONLINE_ARTISTS.pop(aguid, None)
    _ONLINE_ARTISTS[aguid] = info
    if len(_ONLINE_ARTISTS) > _ONLINE_ARTISTS_MAX:
        overflow = len(_ONLINE_ARTISTS) - _ONLINE_ARTISTS_MAX
        for k in list(_ONLINE_ARTISTS.keys())[:overflow]:
            _ONLINE_ARTISTS.pop(k, None)


async def get_online_artist_meta(guid_or_cid: str) -> dict[str, Any] | None:
    raw = str(guid_or_cid or "").strip()
    if raw.startswith("fnos_oa_"):
        aguid = "fnos-oa-" + raw[len("fnos_oa_"):]
    elif raw.startswith("fnos-oa-"):
        aguid = raw
    else:
        return None
    cached = _ONLINE_ARTISTS.pop(aguid, None)
    if cached:
        _ONLINE_ARTISTS[aguid] = cached
        return cached
    aid = aguid[len("fnos-oa-"):]
    if not aid.isdigit():
        return None
    try:
        detail = await fetch_artist_detail(aid, limit=1)
        artist = detail.get("artist") or {}
        if artist.get("name"):
            info = {
                "guid": aguid,
                "id": aid,
                "name": str(artist.get("name") or ""),
                "cover_id": f"fnos_oa_{aid}",
                "cover_url": str(artist.get("cover_url") or ""),
                "album_count": int(artist.get("album_size") or 0),
                "track_count": int(artist.get("music_size") or 0),
            }
            register_online_artist(aid, info)
            return info
    except Exception:
        pass
    return None


def _lru_put(store: dict[str, Any], key: str, val: Any, max_size: int) -> None:
    store.pop(key, None)
    store[key] = val
    while len(store) > max_size:
        oldest = next(iter(store))
        store.pop(oldest, None)


def register_online_artist_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean:
        return ""
    key = hashlib.sha1(clean.casefold().encode("utf-8")).hexdigest()[:12]
    guid = f"fnos-oan-{key}"
    existed = _ONLINE_ARTIST_NAMES.get(guid) == clean
    _lru_put(_ONLINE_ARTIST_NAMES, guid, clean, _ONLINE_QUERY_MAX)
    if not existed:
        _schedule_oe_flush()
    return guid


def get_online_artist_name(guid_or_cid: str) -> str:
    raw = str(guid_or_cid or "").strip()
    if raw.startswith("fnos_oan_"):
        raw = "fnos-oan-" + raw[len("fnos_oan_"):]
    val = _ONLINE_ARTIST_NAMES.pop(raw, None)
    if val is not None:
        _ONLINE_ARTIST_NAMES[raw] = val
        return val
    return ""


def register_online_album_query(album_name: str, artist_name: str = "") -> str:
    al = str(album_name or "").strip()
    ar = str(artist_name or "").strip()
    if not al:
        return ""
    key = hashlib.sha1(f"{al.casefold()}::{ar.casefold()}".encode("utf-8")).hexdigest()[:12]
    guid = f"fnos-oaln-{key}"
    existed = _ONLINE_ALBUM_QUERIES.get(guid) == (al, ar)
    _lru_put(_ONLINE_ALBUM_QUERIES, guid, (al, ar), _ONLINE_QUERY_MAX)
    if not existed:
        _schedule_oe_flush()
    return guid


def get_online_album_query(guid_or_cid: str) -> tuple[str, str] | None:
    raw = str(guid_or_cid or "").strip()
    if raw.startswith("fnos_oaln_"):
        raw = "fnos-oaln-" + raw[len("fnos_oaln_"):]
    val = _ONLINE_ALBUM_QUERIES.pop(raw, None)
    if val is not None:
        _ONLINE_ALBUM_QUERIES[raw] = val
        return val
    return None


def register_online_album_meta(album_id: str, info: dict[str, Any]) -> None:
    aguid = f"fnos-oal-{album_id}"
    _lru_put(_ONLINE_ALBUMS, aguid, info, _ONLINE_ARTISTS_MAX)


async def get_online_album_cover(guid_or_cid: str) -> str:
    raw = str(guid_or_cid or "").strip()
    if raw.startswith("fnos_oal_"):
        aguid = "fnos-oal-" + raw[len("fnos_oal_"):]
    elif raw.startswith("fnos-oal-"):
        aguid = raw
    else:
        return ""
    cached = _ONLINE_ALBUMS.get(aguid)
    if cached and cached.get("cover_url"):
        return str(cached["cover_url"])
    aid = aguid[len("fnos-oal-"):]
    if not aid.isdigit():
        return ""
    try:
        detail = await fetch_album_detail(aid)
        return str(detail.get("cover_url") or "")
    except Exception:
        return ""


async def search_online_artists(query: str, limit: int = 6) -> list[dict[str, Any]]:
    q = (query or "").strip()
    if not q:
        return []
    ck = f"oa_search:{q.lower()}:{limit}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    try:
        data = await _search_netease(q, search_type=100, limit=max(limit, 12))
    except Exception:
        data = {}
    artists_raw = ((data or {}).get("result") or {}).get("artists") or []
    q_cf = q.casefold()
    q_norm = _norm_title_only(q)

    exact_matches: list[dict[str, Any]] = []
    partial_matches: list[dict[str, Any]] = []
    for a in artists_raw:
        nm = str(a.get("name") or "").strip()
        if not nm:
            continue
        nm_cf = nm.casefold()
        nm_norm = _norm_title_only(nm)
        aliases = [
            str(x).strip()
            for x in (a.get("alias") or []) + (a.get("transNames") or [])
            if str(x).strip()
        ]
        aliases_cf = [x.casefold() for x in aliases]
        aliases_norm = [_norm_title_only(x) for x in aliases]
        is_exact = (
            nm_cf == q_cf
            or (q_norm and nm_norm == q_norm)
            or q_cf in aliases_cf
            or (q_norm and q_norm in aliases_norm)
        )
        is_partial = (
            q_cf in nm_cf
            or (len(nm_cf) >= 2 and nm_cf in q_cf)
            or any(q_cf in al for al in aliases_cf)
            or (q_norm and (q_norm in nm_norm or any(q_norm in aln for aln in aliases_norm if aln)))
        )
        if is_exact:
            exact_matches.append(a)
        elif is_partial:
            partial_matches.append(a)

    if exact_matches:
        exact_matches.sort(key=lambda a: int(a.get("musicSize") or 0), reverse=True)
        has_major_exact = any(int(a.get("musicSize") or 0) >= 20 for a in exact_matches)
        if has_major_exact:
            artists_raw = [a for a in exact_matches if int(a.get("musicSize") or 0) >= 5]
        else:
            artists_raw = exact_matches
    elif partial_matches:
        partial_matches.sort(key=lambda a: int(a.get("musicSize") or 0), reverse=True)
        has_major = any(int(a.get("musicSize") or 0) >= 20 for a in partial_matches)
        if has_major:
            filtered = [a for a in partial_matches if int(a.get("musicSize") or 0) >= 10]
            artists_raw = filtered or partial_matches
        else:
            artists_raw = partial_matches
    else:
        artists_raw = []

    out: list[dict[str, Any]] = []
    for a in artists_raw[:limit]:
        aid = str(a.get("id") or "").strip()
        name = str(a.get("name") or "").strip()
        if not aid or not name:
            continue
        info = {
            "guid": f"fnos-oa-{aid}",
            "id": aid,
            "name": name,
            "cover_id": f"fnos_oa_{aid}",
            "cover_url": _norm_netease_img(a.get("picUrl") or a.get("img1v1Url"), 400),
            "album_count": int(a.get("albumSize") or 0),
            "track_count": int(a.get("musicSize") or 0),
        }
        register_online_artist(aid, info)
        out.append(info)
    if out:
        _cache_set(ck, out, ttl=180.0)
    return out


async def get_virtual_playlist_cover(cover_id: str) -> str:
    cid = cover_id.replace("-", "_")
    if _VIRTUAL_PLAYLIST_COVERS.get(cid):
        return _VIRTUAL_PLAYLIST_COVERS[cid]
    pl = next((p for p in VIRTUAL_PLAYLISTS.values() if p["cover_id"] == cid), None)
    if not pl:
        return ""
    try:
        detail = await fetch_playlist_detail(pl["source"], pl["pid"], limit=10)
        cov = str(detail.get("cover_url") or "")
        if not cov:
            tracks = detail.get("tracks") or []
            if tracks:
                cov = str(tracks[0].get("cover_url") or "")
        if cov:
            _VIRTUAL_PLAYLIST_COVERS[cid] = cov
        return cov
    except Exception:
        return ""


def _get_client() -> httpx.AsyncClient:
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
        _SHARED_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=12.0, write=5.0, pool=5.0),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            follow_redirects=True,
        )
    return _SHARED_CLIENT


async def close_shared_client() -> None:
    global _SHARED_CLIENT
    flush_virtual_tracks()
    flush_online_entities()
    if _SHARED_CLIENT is not None and not _SHARED_CLIENT.is_closed:
        await _SHARED_CLIENT.aclose()
    _SHARED_CLIENT = None


def _cache_get(key: str) -> Any | None:
    entry = _TTL_CACHE.get(key)
    if not entry:
        return None
    exp, val = entry
    if time.monotonic() > exp:
        _TTL_CACHE.pop(key, None)
        return None
    _TTL_CACHE.pop(key, None)
    _TTL_CACHE[key] = (exp, val)
    return val


def _cache_set(key: str, val: Any, ttl: float = _CACHE_TTL_SEC) -> Any:
    now = time.monotonic()
    expired = [k for k, (exp, _) in _TTL_CACHE.items() if now > exp]
    for k in expired:
        _TTL_CACHE.pop(k, None)
    _TTL_CACHE.pop(key, None)
    _TTL_CACHE[key] = (now + max(1.0, float(ttl)), val)
    while len(_TTL_CACHE) > _TTL_CACHE_MAX:
        _TTL_CACHE.pop(next(iter(_TTL_CACHE)), None)
    return val


def _norm_netease_img(url: str | None, size: int = 400) -> str:
    if not url:
        return ""
    u = url.strip()
    if u.startswith("http://"):
        u = "https://" + u[7:]
    if "?" not in u and "music.126.net" in u:
        u = f"{u}?param={size}y{size}"
    return u


def _norm_apple_img(url: str | None, size: int = 400) -> str:
    if not url:
        return ""
    return url.replace("100x100bb", f"{size}x{size}bb").replace("200x200bb", f"{size}x{size}bb")


def is_allowed_img_url(url: str) -> bool:
    try:
        p = urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname or p.username is not None or p.password is not None or p.port not in (None, 80, 443):
            return False
        host = p.hostname.lower()
        return any(host.endswith(suf) or host == suf.lstrip(".") for suf in ALLOWED_IMG_SUFFIXES)
    except Exception:
        return False


def _fmt_play_count(n: int | float | None) -> str:
    v = int(n or 0)
    if v >= 100_000_000:
        return f"{v / 100_000_000:.1f}亿"
    if v >= 10_000:
        return f"{round(v / 10_000)}万"
    return str(v) if v > 0 else ""


_OST_PAREN_RE = re.compile(
    r"\s*[\(（\[【][^\)）\]】]*(?:电视剧|电影|网剧|动画|动漫|游戏|宣传曲|主题曲|片头曲|片尾曲|插曲|推广曲|观光|OST|Soundtrack)[^\)）\]】]*[\)）\]】]",
    re.IGNORECASE,
)
_OST_DASH_RE = re.compile(
    r"\s+[-—–]\s+[^\n]*(?:电视剧|电影|网剧|动画|动漫|游戏|宣传曲|主题曲|片头曲|片尾曲|插曲|推广曲|观光|OST|Soundtrack).*$",
    re.IGNORECASE,
)


def _strip_ost_subtitle(title: str) -> str:
    s = _OST_PAREN_RE.sub("", title or "")
    s = _OST_DASH_RE.sub("", s)
    return s.strip()


def _norm_title_only(title: str) -> str:
    tl = _T2S.convert((title or "").strip()).lower()
    return re.sub(r"[\s\-_·.,，。!！?？'’\"()（）\[\]【】]+", "", tl)


def _norm_match_key(title: str, artist: str) -> str:
    t = _norm_title_only(title)
    al = _T2S.convert((artist or "").strip()).lower()
    primary_a = "/".join(sorted(_norm_artist_tokens(al)))
    a = re.sub(r"[\s\-_·.,，。!！?？'’\"()（）\[\]【】]+", "", primary_a)
    return f"{t}|{a}"


def _norm_artist_tokens(artist: str) -> set[str]:
    al = _T2S.convert((artist or "").strip()).lower()
    out: set[str] = set()
    for part in re.split(r"[/,&、;+]|\s+feat\.?\s+|\s+ft\.?\s+", al):
        tok = re.sub(r"[\s\-_·.,，。!！?？'’\"()（）\[\]【】]+", "", part)
        if tok:
            out.add(tok)
    return out


_ARTIST_ALIAS_GROUPS: list[set[str]] = [
    {"alin", "黄丽玲"},
    {"周杰伦", "jaychou"},
    {"林俊杰", "jjlin"},
    {"邓紫棋", "gem", "gem邓紫棋"},
    {"容祖儿", "joeyyung"},
    {"徐佳莹", "lalahsu"},
    {"田馥甄", "hebetien"},
    {"汪苏泷", "silencewang"},
    {"毛不易", "maobuyi"},
    {"张杰", "jasonzhang"},
    {"张靓颖", "janezhang"},
    {"薛之谦", "jokerxue"},
    {"鹿晗", "luhan"},
    {"陈奕迅", "easonchan"},
    {"蔡依林", "jolintsai"},
    {"王力宏", "leehomwang"},
    {"孙燕姿", "stefaniesun"},
    {"陶喆", "davidtao"},
    {"李荣浩", "lironghao"},
    {"张学友", "jackycheung"},
    {"刘德华", "andylau"},
    {"莫文蔚", "karenmok"},
    {"梁静茹", "fishleong"},
    {"苏打绿", "sodagreen", "鱼丁糸"},
    {"五月天", "mayday"},
    {"泽野弘之", "hiroyukisawano"},
    {"高梨康治", "yasuharutakanashi"},
    {"张天赋", "mccheungtinfu"},
]
_ARTIST_ALIAS_INDEX: dict[str, int] = {
    tok: idx for idx, grp in enumerate(_ARTIST_ALIAS_GROUPS) for tok in grp
}


def same_credit(left, right):
    # Never conflate different duet partners just because one artist overlaps.
    if not left or len(left) != len(right):
        return False
    if len(left) == 1:
        return _artist_tokens_equivalent(left, right)
    def canonical(tokens):
        return {_ARTIST_ALIAS_INDEX.get(t, t) for t in tokens}
    return canonical(left) == canonical(right)


def _artist_tokens_equivalent(want_tokens: set[str], have_tokens: set[str]) -> bool:
    if not want_tokens or not have_tokens:
        return False
    if want_tokens & have_tokens:
        return True
    for wa in want_tokens:
        wg = _ARTIST_ALIAS_INDEX.get(wa)
        w_cjk = "".join(re.findall(r"[\u4e00-\u9fff]+", wa))
        for ha in have_tokens:
            if wg is not None and _ARTIST_ALIAS_INDEX.get(ha) == wg:
                return True
            h_cjk = "".join(re.findall(r"[\u4e00-\u9fff]+", ha))
            if len(w_cjk) >= 2 and w_cjk == h_cjk:
                return True
    return False


def _annotate_in_library(payload: dict[str, Any], existing_keys: dict[str, dict[str, Any]] | set[str] | None) -> dict[str, Any]:
    out = dict(payload)
    src = str(payload.get("source") or "")
    is_map = isinstance(existing_keys, dict)
    by_title: dict[str, list[tuple[set[str], dict[str, Any] | None]]] = {}
    if existing_keys:
        if is_map:
            for k, v in existing_keys.items():
                t_part, _, a_part = k.partition("|")
                if not t_part:
                    continue
                ar_raw = str((v or {}).get("artist_str") or a_part)
                toks = _norm_artist_tokens(ar_raw)
                by_title.setdefault(t_part, []).append((toks, v))
                raw_title = str((v or {}).get("title") or "")
                if raw_title:
                    ost_t = _norm_title_only(_strip_ost_subtitle(raw_title))
                    if ost_t and ost_t != t_part:
                        by_title.setdefault(ost_t, []).append((toks, v))
        else:
            for k in existing_keys:
                t_part, _, a_part = k.partition("|")
                if not t_part:
                    continue
                toks = _norm_artist_tokens(a_part)
                by_title.setdefault(t_part, []).append((toks, None))

    tracks = []
    for t in payload.get("tracks") or []:
        nt = dict(t)
        raw_id = str(nt.get("id") or "")
        title = nt.get("title", "")
        artist = nt.get("artist", "")
        vguid = "fnos-ch-" + hashlib.sha1(f"{src}:{raw_id}:{title}:{artist}".encode("utf-8")).hexdigest()[:16]
        nt["vguid"] = vguid
        register_virtual_track(
            vguid,
            {
                "vguid": vguid,
                "source": src,
                "netease_id": raw_id if src in ("netease", "artist") and raw_id.isdigit() else "",
                "title": title,
                "artist": artist,
                "artists_meta": nt.get("artists_meta") or [],
                "album": nt.get("album", ""),
                "album_id": str(nt.get("album_id") or ""),
                "cover_url": nt.get("cover_url", ""),
                "duration_ms": int(nt.get("duration_ms") or 0),
            },
        )
        if existing_keys:
            mkey = _norm_match_key(title, artist)
            t_part = mkey.partition("|")[0]
            ost_part = _norm_title_only(_strip_ost_subtitle(title))
            title_cands = [t_part] if ost_part == t_part or not ost_part else [t_part, ost_part]
            if is_map:
                hit = existing_keys.get(mkey)
                if hit is None:
                    want_toks = _norm_artist_tokens(artist)
                    if payload.get("artist_aliases") and _artist_tokens_equivalent(want_toks, _norm_artist_tokens(str(payload.get("name") or ""))):
                        for al_nm in payload.get("artist_aliases") or []:
                            want_toks |= _norm_artist_tokens(str(al_nm))
                    for tc in title_cands:
                        if tc and tc in by_title:
                            for have_toks, cand in by_title[tc]:
                                if same_credit(_norm_artist_tokens(artist), have_toks):
                                    hit = cand
                                    break
                        if hit is not None:
                            break
                nt["in_library"] = hit is not None
                if hit is not None:
                    nt["local_guid"] = hit.get("guid", "")
                    nt["local_cover_guid"] = hit.get("cover_guid", "")
                    nt["local_suffix"] = hit.get("suffix", "")
                    nt["local_size"] = int(hit.get("size") or 0)
                    nt["local_is_favorite"] = bool(hit.get("is_favorite"))
            else:
                matched = mkey in existing_keys
                if not matched:
                    want_toks = _norm_artist_tokens(artist)
                    if payload.get("artist_aliases") and _artist_tokens_equivalent(want_toks, _norm_artist_tokens(str(payload.get("name") or ""))):
                        for al_nm in payload.get("artist_aliases") or []:
                            want_toks |= _norm_artist_tokens(str(al_nm))
                    for tc in title_cands:
                        if tc and tc in by_title and any(same_credit(_norm_artist_tokens(artist), have_toks) for have_toks, _ in by_title[tc]):
                            matched = True
                            break
                nt["in_library"] = matched
        tracks.append(nt)
    out["tracks"] = tracks
    return out

async def fetch_netease_lyric(song_id: str) -> str:
    sid = str(song_id or "").strip()
    if not sid or not sid.isdigit():
        return ""
    cache_key = f"ne_lrc:{sid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return str(cached)
    try:
        data = await _get_json_retry(
            f"https://music.163.com/api/song/lyric?id={quote(sid)}&lv=1&kv=1&tv=-1",
            _NETEASE_HEADERS,
            retries=1,
        )
        lrc = ((data.get("lrc") or {}).get("lyric") or "").strip()
        return str(_cache_set(cache_key, lrc))
    except Exception:
        return ""


async def _get_json_retry(url: str, headers: dict[str, str], retries: int = 2) -> dict[str, Any]:
    client = _get_client()
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            r = await client.get(url, headers=headers)
            if r.status_code == 200:
                return r.json() or {}
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                await asyncio.sleep(0.25)
    if last_exc:
        raise last_exc
    return {}


async def _search_netease(query: str, search_type: int, limit: int = 8) -> dict[str, Any]:
    """Query NetEase search via cloudsearch/pc first, falling back to search/get/web."""
    q = quote((query or "").strip())
    urls = [
        f"https://music.163.com/api/cloudsearch/pc?s={q}&type={search_type}&offset=0&limit={limit}",
        f"https://music.163.com/api/search/get/web?s={q}&type={search_type}&offset=0&limit={limit}",
    ]
    last_exc: Exception | None = None
    last_data: dict[str, Any] = {}
    for url in urls:
        try:
            data = await _get_json_retry(url, _NETEASE_HEADERS, retries=1)
            if isinstance(data, dict) and data:
                last_data = data
                res = data.get("result") or {}
                has_items = any(res.get(k) for k in ("artists", "albums", "songs", "playlists"))
                if int(data.get("code") or 0) == 200 and has_items:
                    return data
        except Exception as exc:
            last_exc = exc
    if last_data:
        return last_data
    if last_exc:
        raise last_exc
    return {}


async def _fetch_netease_toplist_meta() -> dict[str, dict[str, Any]]:
    cached = _cache_get("ne_toplist_meta")
    if cached is not None:
        return cached
    out: dict[str, dict[str, Any]] = {}
    try:
        data = await _get_json_retry("https://music.163.com/api/toplist", _NETEASE_HEADERS)
        for it in data.get("list") or []:
            cid = str(it.get("id") or "")
            if cid:
                out[cid] = {
                    "name": it.get("name") or "",
                    "cover": _norm_netease_img(it.get("coverImgUrl"), 400),
                    "updateFrequency": it.get("updateFrequency") or "",
                    "description": it.get("description") or "",
                    "playCount": _fmt_play_count(it.get("playCount")),
                }
    except Exception as exc:
        log.warning("fetch netease toplist failed: %s", exc)
    if out:
        return _cache_set("ne_toplist_meta", out)
    return out


def _read_apple_chart(region: str) -> dict[str, Any] | None:
    try:
        data = json.loads((_APPLE_CACHE_DIR / f"{region}.json").read_text(encoding="utf-8"))
        if data.get("source") == "apple" and data.get("id") == region and data.get("tracks"):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _save_apple_chart(region: str, data: dict[str, Any]) -> None:
    tmp = None
    try:
        _APPLE_CACHE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=_APPLE_CACHE_DIR, delete=False) as f:
            tmp = Path(f.name)
            json.dump(data, f, ensure_ascii=False)
        tmp.replace(_APPLE_CACHE_DIR / f"{region}.json")
    except OSError:
        log.warning("Could not persist Apple chart %s", region, exc_info=True)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


async def _load_apple_chart(region: str, url: str, cache_key: str) -> dict[str, Any]:
    data = await _get_json_retry(url, _APPLE_HEADERS, retries=1)
    items = (data.get("feed") or {}).get("results") or []
    if not items:
        raise RuntimeError("Apple 榜单暂时没有数据")
    tracks: list[dict[str, Any]] = []
    for idx, s in enumerate(items[:50], 1):
        tracks.append(
            {
                "rank": idx,
                "id": str(s.get("id") or idx),
                "title": s.get("name") or "",
                "artist": s.get("artistName") or "",
                "album": s.get("collectionName") or s.get("name") or "",
                "cover_url": _norm_apple_img(s.get("artworkUrl100"), 300),
                "duration_ms": 0,
                "release_date": s.get("releaseDate") or "",
            }
        )
    label_map = {
        "cn": ("Apple Music 华语热歌", "Apple 官方中国大陆实时热门单曲榜"),
        "us": ("Apple Music 欧美热歌", "Apple Music United States Top Songs"),
        "jp": ("Apple Music 日本热歌", "Apple Music Japan Top Songs"),
    }
    name, desc = label_map.get(region, ("Apple Music 热门榜", ""))
    cover = _norm_apple_img(items[0].get("artworkUrl100"), 400) if items else ""
    res = {
        "source": "apple",
        "id": region,
        "name": name,
        "description": desc,
        "cover_url": cover,
        "update_text": "Apple 实时更新",
        "track_count": len(tracks),
        "tracks": tracks,
    }
    _apple_chart_cache[region] = (time.monotonic(), res)
    _cache_set(cache_key, res)
    await asyncio.to_thread(_save_apple_chart, region, res)
    return res


def _map_netease_song_item(t: dict[str, Any], rank: int) -> dict[str, Any]:
    ar_list = t.get("ar") or t.get("artists") or []
    artists_meta = [
        {"id": str(a.get("id") or ""), "name": str(a.get("name") or "").strip()}
        for a in ar_list
        if a.get("name")
    ]
    artists = " / ".join(a["name"] for a in artists_meta)
    al = t.get("al") or t.get("album") or {}
    return {
        "rank": rank,
        "id": str(t.get("id") or rank),
        "title": t.get("name") or "",
        "artist": artists,
        "artists_meta": artists_meta,
        "album": al.get("name") or "",
        "album_id": str(al.get("id") or ""),
        "cover_url": _norm_netease_img(al.get("picUrl") or al.get("blurPicUrl"), 300),
        "duration_ms": int(t.get("dt") or t.get("duration") or 0),
    }


async def fetch_playlist_detail(
    source: str,
    pid: str,
    limit: int = 50,
    offset: int = 0,
    existing_keys: dict[str, Any] | set[str] | None = None,
) -> dict[str, Any]:
    limit = max(1, min(100, int(limit or 50)))
    offset = max(0, int(offset or 0))
    if source == "apple":
        pid = pid if pid in ("cn", "us", "jp") else "cn"
    cache_key = (
        f"pl:apple:{pid}:50"
        if source == "apple"
        else f"pl:{source}:{pid}:{offset}:{limit}"
    )

    def present(payload: dict[str, Any]) -> dict[str, Any]:
        for pl_info in VIRTUAL_PLAYLISTS.values():
            if pl_info["source"] == source and pl_info["pid"] == pid and payload.get("cover_url"):
                _VIRTUAL_PLAYLIST_COVERS[pl_info["cover_id"]] = str(payload["cover_url"])
        all_tracks = payload.get("tracks") or []
        if source == "apple":
            total_cnt = len(all_tracks)
            sliced = all_tracks[offset : offset + limit]
            visible = {
                **payload,
                "total": total_cnt,
                "track_count": total_cnt,
                "offset": offset,
                "limit": limit,
                "has_more": (offset + len(sliced)) < total_cnt,
                "tracks": sliced,
            }
            return _annotate_in_library(visible, existing_keys)
        return _annotate_in_library(payload, existing_keys)

    cached = _cache_get(cache_key)
    if cached is not None:
        return present(cached)

    if source == "apple":
        region = pid
        url = f"https://rss.marketingtools.apple.com/api/v2/{region}/music/most-played/50/songs.json"
        task = _apple_chart_requests.get(region)
        if task is None or task.done():
            task = asyncio.create_task(_load_apple_chart(region, url, cache_key))
            _apple_chart_requests[region] = task
            task.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
        now_m = time.monotonic()
        mem_entry = _apple_chart_cache.get(region)
        if not mem_entry or (now_m - mem_entry[0]) > _APPLE_MEMORY_MAX_AGE_SEC:
            saved = await asyncio.to_thread(_read_apple_chart, region)
            if saved:
                mem_entry = (now_m, saved)
                _apple_chart_cache[region] = mem_entry
        if mem_entry and (now_m - mem_entry[0]) <= _APPLE_MEMORY_MAX_AGE_SEC:
            return present(mem_entry[1])
        return present(await asyncio.shield(task))

    # NetEase playlist / chart: fetch & cache metadata + ordered trackIds so any page is fast
    meta_key = f"pl_meta:netease:{pid}"
    meta = _cache_get(meta_key)
    q_pid = quote(str(pid))
    if meta is None:
        pl: dict[str, Any] = {}
        try:
            d = await _get_json_retry(
                f"https://music.163.com/api/v6/playlist/detail?id={q_pid}&n=50&s=0",
                _NETEASE_HEADERS,
                retries=2,
            )
            pl = d.get("playlist") or {}
        except Exception as exc:
            log.warning("NetEase v6 playlist detail failed for %s (%s), trying fallback", pid, exc)
        if not pl.get("tracks") and not pl.get("trackIds"):
            try:
                d_fb = await _get_json_retry(
                    f"https://music.163.com/api/playlist/detail?id={q_pid}",
                    _NETEASE_HEADERS,
                    retries=1,
                )
                pl = d_fb.get("result") or d_fb.get("playlist") or pl
            except Exception as exc:
                log.warning("NetEase legacy playlist detail also failed for %s: %s", pid, exc)

        embedded = pl.get("tracks") or []
        track_ids = [str(x.get("id")) for x in (pl.get("trackIds") or []) if x.get("id")]
        if not track_ids and embedded:
            track_ids = [str(t.get("id")) for t in embedded if t.get("id")]
        total_cnt = max(int(pl.get("trackCount") or 0), len(track_ids), len(embedded))
        if not embedded and not track_ids:
            raise RuntimeError("歌单数据源响应超时或暂无曲目，请稍后重试")
        meta = _cache_set(
            meta_key,
            {
                "name": pl.get("name") or "在线歌单",
                "description": (pl.get("description") or "").strip(),
                "cover_url": _norm_netease_img(pl.get("coverImgUrl"), 400),
                "play_count": _fmt_play_count(pl.get("playCount")),
                "track_count": total_cnt,
                "track_ids": track_ids,
                "embedded": embedded,
            },
        )

    embedded = meta.get("embedded") or []
    track_ids = meta.get("track_ids") or []
    total_cnt = max(int(meta.get("track_count") or 0), len(track_ids), len(embedded))

    tracks: list[dict[str, Any]] = []
    if offset < len(embedded) and (offset + limit <= len(embedded) or not track_ids):
        for idx, t in enumerate(embedded[offset : offset + limit], offset + 1):
            tracks.append(_map_netease_song_item(t, idx))
    elif track_ids and offset < len(track_ids):
        slice_ids = track_ids[offset : offset + limit]
        song_map: dict[str, dict[str, Any]] = {
            str(t.get("id")): t for t in embedded if t.get("id")
        }
        missing_ids = [tid for tid in slice_ids if tid not in song_map]
        for chunk_start in range(0, len(missing_ids), 80):
            chunk = missing_ids[chunk_start : chunk_start + 80]
            c_param = quote("[" + ",".join(f'{{"id":{tid}}}' for tid in chunk if str(tid).isdigit()) + "]")
            try:
                sd = await _get_json_retry(
                    f"https://music.163.com/api/v3/song/detail?c={c_param}",
                    _NETEASE_HEADERS,
                    retries=2,
                )
                for st in sd.get("songs") or []:
                    if st.get("id"):
                        song_map[str(st.get("id"))] = st
            except Exception as exc:
                log.warning("NetEase song/detail failed for playlist %s offset=%s: %s", pid, offset, exc)
        for idx, tid in enumerate(slice_ids, offset + 1):
            st = song_map.get(tid)
            if st:
                tracks.append(_map_netease_song_item(st, idx))

    if not tracks and offset == 0:
        raise RuntimeError("歌单数据源响应超时或暂无曲目，请稍后重试")

    res = {
        "source": "netease",
        "id": str(pid),
        "name": meta["name"],
        "description": meta["description"],
        "cover_url": meta["cover_url"],
        "play_count": meta["play_count"],
        "update_text": f"共 {total_cnt} 首曲目" if total_cnt else f"{len(tracks)} 首曲目",
        "track_count": total_cnt,
        "total": total_cnt,
        "offset": offset,
        "limit": limit,
        "has_more": bool(tracks) and ((offset + len(tracks)) < total_cnt),
        "tracks": tracks,
    }
    for pl_info in VIRTUAL_PLAYLISTS.values():
        if pl_info["source"] == "netease" and pl_info["pid"] == str(pid) and res.get("cover_url"):
            _VIRTUAL_PLAYLIST_COVERS[pl_info["cover_id"]] = str(res["cover_url"])
    if tracks:
        _cache_set(cache_key, res)
    return _annotate_in_library(res, existing_keys)


async def fetch_artists_by_region(region: str = "1", limit: int = 16) -> list[dict[str, Any]]:
    reg = region if region in ("1", "2", "3", "4") else "1"
    cache_key = f"artists:{reg}:{limit}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    items: list[dict[str, Any]] = []
    data = await _get_json_retry(
        f"https://music.163.com/api/toplist/artist?type={reg}",
        _NETEASE_HEADERS,
    )
    arr = (data.get("list") or {}).get("artists") or []
    for ar in arr[:limit]:
        items.append(
            {
                "id": str(ar.get("id") or ""),
                "name": ar.get("name") or "",
                "cover_url": _norm_netease_img(ar.get("img1v1Url") or ar.get("picUrl"), 300),
                "music_size": int(ar.get("musicSize") or 0),
                "album_size": int(ar.get("albumSize") or 0),
            }
        )
    if not items:
        raise RuntimeError("热门歌手数据暂不可用，请稍后重试")
    return _cache_set(cache_key, items)


async def _fetch_artist_meta(artist_id: str) -> dict[str, Any]:
    meta_key = f"artist_meta:{artist_id}"
    cached = _cache_get(meta_key)
    if cached is not None:
        return cached
    try:
        d = await _get_json_retry(
            f"https://music.163.com/api/v1/artist/{quote(str(artist_id))}",
            _NETEASE_HEADERS,
            retries=1,
        )
        ar = d.get("artist") or {}
        if ar:
            return _cache_set(
                meta_key,
                {
                    "id": str(ar.get("id") or artist_id),
                    "name": str(ar.get("name") or ""),
                    "aliases": [str(ar.get("name") or ""), *(ar.get("alias") or []), *(ar.get("transNames") or [])],
                    "cover_url": _norm_netease_img(ar.get("img1v1Url") or ar.get("picUrl"), 300),
                    "music_size": int(ar.get("musicSize") or 0),
                    "album_size": int(ar.get("albumSize") or 0),
                },
            )
    except Exception as exc:
        log.debug("artist meta fetch failed for %s: %s", artist_id, exc)
    return {}


async def fetch_artist_detail(
    artist_id: str,
    name_hint: str = "",
    cover_hint: str = "",
    limit: int = 50,
    offset: int = 0,
    existing_keys: dict[str, Any] | set[str] | None = None,
) -> dict[str, Any]:
    limit = max(1, min(100, int(limit or 50)))
    offset = max(0, int(offset or 0))
    cache_key = f"artist_songs:{artist_id}:{offset}:{limit}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _annotate_in_library(cached, existing_keys)

    q_aid = quote(str(artist_id))
    meta_task = asyncio.create_task(_fetch_artist_meta(str(artist_id)))
    songs_data: dict[str, Any] = {}
    try:
        songs_data = await _get_json_retry(
            f"https://music.163.com/api/v1/artist/songs?id={q_aid}&offset={offset}&limit={limit}&order=hot",
            _NETEASE_HEADERS,
            retries=2,
        )
    except Exception as exc:
        log.warning("NetEase artist/songs failed for %s offset=%s: %s", artist_id, offset, exc)

    songs = songs_data.get("songs") or []
    total_cnt = int(songs_data.get("total") or 0)
    more_flag = songs_data.get("more")

    if not songs and offset == 0:
        try:
            top_data = await _get_json_retry(
                f"https://music.163.com/api/v1/artist/top/song?id={q_aid}",
                _NETEASE_HEADERS,
                retries=2,
            )
            songs = (top_data.get("songs") or [])[:limit]
            total_cnt = max(total_cnt, len(top_data.get("songs") or []))
        except Exception as exc:
            log.warning("NetEase artist/top/song fallback failed for %s: %s", artist_id, exc)

    ar_meta = await meta_task
    tracks: list[dict[str, Any]] = []
    inferred_name = name_hint or str(ar_meta.get("name") or "")
    inferred_cover = cover_hint or str(ar_meta.get("cover_url") or "")
    for idx, t in enumerate(songs[:limit], offset + 1):
        mapped = _map_netease_song_item(t, idx)
        if not inferred_name and mapped["artist"]:
            inferred_name = mapped["artist"].split(" / ")[0]
        if not inferred_cover and mapped["cover_url"]:
            inferred_cover = mapped["cover_url"]
        tracks.append(mapped)

    if not tracks and offset == 0:
        raise RuntimeError("未能获取该歌手的热门曲目，请稍后重试")

    music_size = max(total_cnt, int(ar_meta.get("music_size") or 0), offset + len(tracks))
    album_size = int(ar_meta.get("album_size") or 0)
    has_more = (
        bool(more_flag)
        if more_flag is not None and tracks
        else (bool(tracks) and (offset + len(tracks)) < music_size)
    )

    res = {
        "source": "artist",
        "id": str(artist_id),
        "name": inferred_name or "热门歌手",
        "description": f"在线曲库共 {music_size} 首 · 支持试听与无损下载入库",
        "cover_url": inferred_cover,
        "music_size": music_size,
        "album_size": album_size,
        "update_text": f"共 {music_size} 首" if music_size else f"{len(tracks)} 首",
        "track_count": music_size,
        "total": music_size,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "tracks": tracks,
        "is_artist": True,
        "artist_aliases": ar_meta.get("aliases") or ([inferred_name] if inferred_name else []),
        "artist": {
            "id": str(artist_id),
            "name": inferred_name or "热门歌手",
            "cover_url": inferred_cover,
            "music_size": music_size,
            "album_size": album_size,
        },
    }
    _cache_set(cache_key, res)
    return _annotate_in_library(res, existing_keys)


async def fetch_artist_detail_by_name(
    artist_name: str,
    cover_hint: str = "",
    limit: int = 50,
    offset: int = 0,
    existing_keys: dict[str, Any] | set[str] | None = None,
) -> dict[str, Any]:
    clean_name = (artist_name or "").strip()
    if not clean_name:
        raise ValueError("歌手名称不能为空")

    matched = await _resolve_artist_profile_by_name(clean_name)

    detail = await fetch_artist_detail(
        matched["id"],
        name_hint=matched["name"] or clean_name,
        cover_hint=matched.get("cover_url") or cover_hint,
        limit=limit,
        offset=offset,
        existing_keys=None,
    )
    enriched = dict(detail)
    if matched.get("aliases"):
        enriched["artist_aliases"] = list(dict.fromkeys([*(enriched.get("artist_aliases") or []), *matched["aliases"]]))
    music_size = max(int(matched.get("music_size") or 0), int(enriched.get("music_size") or 0))
    album_size = max(int(matched.get("album_size") or 0), int(enriched.get("album_size") or 0))
    if music_size > 0:
        enriched["music_size"] = music_size
        enriched["album_size"] = album_size
        enriched["total"] = music_size
        enriched["track_count"] = music_size
        enriched["has_more"] = bool(enriched.get("tracks")) and ((offset + len(enriched.get("tracks") or [])) < music_size)
        enriched["description"] = (
            f"线上曲库收录 {music_size} 首 · {album_size} 张专辑 · 支持试听与无损下载入库"
        )
    return _annotate_in_library(enriched, existing_keys)


async def _resolve_artist_profile_by_name(artist_name: str) -> dict[str, Any]:
    clean_name = (artist_name or "").strip()
    if not clean_name:
        raise ValueError("歌手名称不能为空")
    lookup_key = f"artist_lookup:{clean_name.casefold()}"
    matched = _cache_get(lookup_key)
    if matched is not None:
        return matched
    data = await _search_netease(clean_name, search_type=100, limit=8)
    candidates = (data.get("result") or {}).get("artists") or []
    if not candidates:
        raise RuntimeError(f"未在线上曲库找到歌手「{clean_name}」")
    target_cf = clean_name.casefold()

    def _artist_rank(ar: dict[str, Any]) -> tuple[int, int]:
        nm = str(ar.get("name") or "").strip().casefold()
        aliases = [str(x).strip().casefold() for x in (ar.get("alias") or []) + (ar.get("transNames") or [])]
        ms = int(ar.get("musicSize") or 0)
        if (nm == target_cf or target_cf in aliases) and ms >= 20:
            tier = 0
        elif (target_cf in nm or (nm and nm in target_cf)) and ms >= 20:
            tier = 1
        elif nm == target_cf or target_cf in aliases:
            tier = 2
        elif target_cf in nm:
            tier = 3
        else:
            tier = 4
        return (tier, -ms)

    chosen = min(candidates, key=_artist_rank)
    return _cache_set(
        lookup_key,
        {
            "id": str(chosen.get("id") or ""),
            "name": chosen.get("name") or clean_name,
            "aliases": [clean_name, chosen.get("name") or "", *(chosen.get("alias") or []), *(chosen.get("transNames") or [])],
            "cover_url": _norm_netease_img(chosen.get("img1v1Url") or chosen.get("picUrl"), 300),
            "music_size": int(chosen.get("musicSize") or 0),
            "album_size": int(chosen.get("albumSize") or 0),
        },
    )


async def fetch_artist_albums(
    artist_id: str,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    aid = str(artist_id or "").strip()
    if not aid.isdigit():
        raise ValueError("无效的在线歌手 ID")
    limit = max(1, min(100, int(limit or 30)))
    offset = max(0, int(offset or 0))
    ck = f"artist_albums:{aid}:{offset}:{limit}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached

    data, meta = await asyncio.gather(
        _get_json_retry(
            f"https://music.163.com/api/artist/albums/{quote(aid)}?offset={offset}&limit={limit}",
            _NETEASE_HEADERS,
            retries=2,
        ),
        _fetch_artist_meta(aid),
    )
    hot = data.get("hotAlbums") or []
    albums: list[dict[str, Any]] = []
    for al in hot:
        al_id = str(al.get("id") or "").strip()
        al_name = str(al.get("name") or "").strip()
        if not al_id or not al_name:
            continue
        cov = _norm_netease_img(al.get("picUrl") or al.get("blurPicUrl"), 400)
        pub_ms = int(al.get("publishTime") or 0)
        rel_year = None
        if pub_ms > 0:
            try:
                rel_year = time.gmtime(pub_ms / 1000.0).tm_year
            except Exception:
                rel_year = None
        ar_raw = al.get("artists") or ([al.get("artist")] if al.get("artist") else [])
        artists_meta = [
            {"id": str(a.get("id") or ""), "name": str(a.get("name") or "").strip()}
            for a in ar_raw
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        ]
        register_online_album_meta(al_id, {"id": al_id, "name": al_name, "cover_url": cov})
        albums.append(
            {
                "id": al_id,
                "guid": f"fnos-oal-{al_id}",
                "name": al_name,
                "cover_id": f"fnos_oal_{al_id}",
                "cover_url": cov,
                "year": rel_year,
                "track_count": int(al.get("size") or 0),
                "artists_meta": artists_meta,
            }
        )
    total = max(int(meta.get("album_size") or 0), offset + len(albums) + (1 if data.get("more") else 0))
    res = {"total": total, "has_more": bool(data.get("more")), "albums": albums}
    if albums or offset > 0:
        _cache_set(ck, res)
    return res


async def fetch_artist_albums_by_name(
    artist_name: str,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    matched = await _resolve_artist_profile_by_name(artist_name)
    return await fetch_artist_albums(matched["id"], limit=limit, offset=offset)


async def fetch_album_detail(
    album_id: str,
    existing_keys: dict[str, Any] | set[str] | None = None,
) -> dict[str, Any]:
    aid = str(album_id or "").strip()
    if not aid.isdigit():
        raise ValueError("无效的在线专辑 ID")
    cache_key = f"album_detail:{aid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _annotate_in_library(cached, existing_keys)

    data = await _get_json_retry(
        f"https://music.163.com/api/v1/album/{quote(aid)}",
        _NETEASE_HEADERS,
        retries=2,
    )
    al = data.get("album") or {}
    songs = data.get("songs") or []
    if not al and not songs:
        raise RuntimeError("未能获取该在线专辑详情")

    album_name = str(al.get("name") or "未知专辑").strip()
    cover_url = _norm_netease_img(al.get("picUrl") or al.get("blurPicUrl"), 400)
    ar_raw = al.get("artists") or ([al.get("artist")] if al.get("artist") else [])
    artists_meta = [
        {"id": str(a.get("id") or ""), "name": str(a.get("name") or "").strip()}
        for a in ar_raw
        if isinstance(a, dict) and str(a.get("name") or "").strip()
    ]
    pub_ms = int(al.get("publishTime") or 0)
    rel_year = None
    if pub_ms > 0:
        try:
            rel_year = time.gmtime(pub_ms / 1000.0).tm_year
        except Exception:
            rel_year = None

    tracks: list[dict[str, Any]] = []
    for idx, s in enumerate(songs, 1):
        s_copy = dict(s)
        sal = dict(s_copy.get("al") or s_copy.get("album") or {})
        if not sal.get("id"):
            sal["id"] = aid
        if not sal.get("name"):
            sal["name"] = album_name
        if not sal.get("picUrl") and not sal.get("blurPicUrl") and cover_url:
            sal["picUrl"] = cover_url
        s_copy["al"] = sal
        mapped = _map_netease_song_item(s_copy, idx)
        if not mapped["cover_url"]:
            mapped["cover_url"] = cover_url
        tracks.append(mapped)

    res = {
        "source": "album",
        "id": aid,
        "name": album_name,
        "cover_url": cover_url,
        "year": rel_year,
        "artists_meta": artists_meta,
        "track_count": len(tracks),
        "tracks": tracks,
    }
    register_online_album_meta(aid, {"id": aid, "name": album_name, "cover_url": cover_url})
    _cache_set(cache_key, res)
    return _annotate_in_library(res, existing_keys)


async def fetch_album_detail_by_query(
    album_name: str,
    artist_name: str = "",
    existing_keys: dict[str, Any] | set[str] | None = None,
) -> dict[str, Any]:
    clean_album = (album_name or "").strip()
    clean_artist = (artist_name or "").strip()
    if not clean_album:
        raise ValueError("专辑名称不能为空")
    lk = f"album_lookup:{clean_album.casefold()}::{clean_artist.casefold()}"
    aid = _cache_get(lk)
    if not aid:
        q = f"{clean_album} {clean_artist}".strip()
        data = await _search_netease(q, search_type=10, limit=8)
        albums = (data.get("result") or {}).get("albums") or []
        if not albums and clean_artist:
            data = await _search_netease(clean_album, search_type=10, limit=8)
            albums = (data.get("result") or {}).get("albums") or []
        if not albums:
            raise RuntimeError(f"未在线上曲库找到专辑《{clean_album}》")
        al_cf = clean_album.casefold()
        ar_cf = clean_artist.casefold()

        def _score(a: dict[str, Any]) -> tuple[int, int]:
            nm = str(a.get("name") or "").strip().casefold()
            an = str((a.get("artist") or {}).get("name") or "").strip().casefold()
            sz = int(a.get("size") or 0)
            exact_al = 0 if nm == al_cf else (1 if al_cf in nm else 2)
            exact_ar = 0 if (not ar_cf or ar_cf in an or an in ar_cf) else 1
            return (exact_al * 2 + exact_ar, -sz)

        chosen = min(albums, key=_score)
        aid = str(chosen.get("id") or "")
        if not aid:
            raise RuntimeError(f"未在线上曲库找到专辑《{clean_album}》")
        _cache_set(lk, aid)
    return await fetch_album_detail(aid, existing_keys=existing_keys)


async def fetch_new_songs(area: str = "0", limit: int = 18) -> list[dict[str, Any]]:
    area_id = area if area in ("0", "7", "96", "8", "16") else "0"
    cache_key = f"new_songs:{area_id}:{limit}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    items: list[dict[str, Any]] = []
    data = await _get_json_retry(
        f"https://music.163.com/api/v1/discovery/new/songs?type={area_id}",
        _NETEASE_HEADERS,
    )
    for t in (data.get("data") or [])[:limit]:
        al = t.get("album") or {}
        artists = " / ".join(a.get("name", "") for a in (t.get("artists") or []) if a.get("name"))
        items.append(
            {
                "id": str(t.get("id") or ""),
                "title": t.get("name") or "",
                "artist": artists,
                "album": al.get("name") or "",
                "cover_url": _norm_netease_img(al.get("picUrl") or al.get("blurPicUrl"), 400),
                "duration_ms": int(t.get("duration") or 0),
            }
        )
    if not items:
        raise RuntimeError("新歌数据暂不可用，请稍后重试")
    return _cache_set(cache_key, items)


async def fetch_playlists_by_cat(cat: str = "推荐", limit: int = 12) -> list[dict[str, Any]]:
    clean_cat = cat.strip() or "推荐"
    cache_key = f"pl_cat:{clean_cat}:{limit}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    out: list[dict[str, Any]] = []
    if clean_cat == "推荐":
        data = await _get_json_retry(
            f"https://music.163.com/api/personalized/playlist?limit={limit}",
            _NETEASE_HEADERS,
        )
        for p in data.get("result") or []:
            out.append(
                {
                    "source": "netease",
                    "id": str(p.get("id") or ""),
                    "name": p.get("name") or "",
                    "cover_url": _norm_netease_img(p.get("picUrl"), 400),
                    "play_count": _fmt_play_count(p.get("playCount")),
                    "track_count": int(p.get("trackCount") or 0),
                }
            )
    else:
        data = await _get_json_retry(
            f"https://music.163.com/api/playlist/list?cat={quote(clean_cat)}&order=hot&limit={limit}&offset=0",
            _NETEASE_HEADERS,
        )
        for p in data.get("playlists") or []:
            out.append(
                {
                    "source": "netease",
                    "id": str(p.get("id") or ""),
                    "name": p.get("name") or "",
                    "cover_url": _norm_netease_img(p.get("coverImgUrl"), 400),
                    "play_count": _fmt_play_count(p.get("playCount")),
                    "track_count": int(p.get("trackCount") or 0),
                }
            )
    if not out:
        raise RuntimeError("精选歌单暂不可用，请稍后重试")
    return _cache_set(cache_key, out)


_home_refresh: asyncio.Task | None = None
_home_sections: dict[str, tuple[float, Any]] = {}
_HOME_SECTION_MAX_AGE_SEC = 6 * 3600.0


async def fetch_channels_home() -> dict[str, Any]:
    global _home_refresh
    cached = _cache_get("channels_home")
    if cached is not None:
        return cached
    if _home_refresh is None or _home_refresh.done():
        _home_refresh = asyncio.create_task(_refresh_channels_home())
    return await asyncio.shield(_home_refresh)


async def _refresh_channels_home() -> dict[str, Any]:
    async def section(key, fetch):
        try:
            async with asyncio.timeout(3.0):
                value = await fetch
            if value:
                _home_sections[key] = (time.monotonic(), value)
                return value
        except Exception:
            log.debug("Channel section unavailable: %s", key, exc_info=True)
        fallback = _home_sections.get(key)
        if fallback and (time.monotonic() - fallback[0]) <= _HOME_SECTION_MAX_AGE_SEC:
            return fallback[1]
        return None

    results = await asyncio.gather(
        section("toplists", _fetch_netease_toplist_meta()),
        section("trending", fetch_playlist_detail("netease", "19723756", limit=50)),
        section("popular", fetch_playlist_detail("netease", "3778678", limit=50)),
        section("new_chart", fetch_playlist_detail("netease", "3779629", limit=50)),
        section("apple_cn", fetch_playlist_detail("apple", "cn", limit=50)),
        section("apple_us", fetch_playlist_detail("apple", "us", limit=50)),
        section("apple_jp", fetch_playlist_detail("apple", "jp", limit=50)),
        section("new_songs", fetch_new_songs("0", limit=18)),
        section("playlists", fetch_playlists_by_cat("推荐", limit=12)),
        section("artists", fetch_artists_by_region("1", limit=16)),
    )
    if not any(results):
        raise RuntimeError("在线频道暂时不可用")
    degraded = not all(results)
    (
        toplist_meta,
        ne_pl0,
        ne_pl1,
        ne_pl2,
        apple_cn,
        apple_us,
        apple_jp,
        new_songs,
        playlists,
        artists,
    ) = results

    if not toplist_meta:
        toplist_meta = {}
    if not new_songs:
        new_songs = []
    if not playlists:
        playlists = []
    if not artists:
        artists = []

    def _safe_tracks(res: Any) -> tuple[str, list[dict[str, str]], list[str]]:
        if isinstance(res, Exception) or not isinstance(res, dict):
            return "", [], []
        cov = res.get("cover_url") or ""
        raw_t = res.get("tracks") or []
        top3 = [
            {"title": t.get("title", ""), "artist": t.get("artist", "")}
            for t in raw_t[:3]
        ]
        top_covers = [t.get("cover_url", "") for t in raw_t if t.get("cover_url")][:4]
        return cov, top3, top_covers

    featured_charts: list[dict[str, Any]] = []
    accent_map = {
        "19723756": ("#5b5ce6", "#8b5cf6", "TOP 50"),
        "3778678": ("#fa2d48", "#ff6b6b", "TOP 50"),
        "3779629": ("#0ea5e9", "#10b981", "NEW"),
        "cn": ("#e11d48", "#f97316", "APPLE"),
    }
    for cfg, detail_res in [
        (NETEASE_FEATURED_CHARTS[0], ne_pl0),
        (NETEASE_FEATURED_CHARTS[1], ne_pl1),
        (NETEASE_FEATURED_CHARTS[2], ne_pl2),
        (APPLE_CHARTS[0], apple_cn),
    ]:
        meta = toplist_meta.get(cfg["id"], {}) if cfg["source"] == "netease" else {}
        cov, top3, top_covers = _safe_tracks(detail_res)
        c1, c2, badge = accent_map.get(cfg["id"], ("#fa2d48", "#f43f5e", "TOP"))
        featured_charts.append(
            {
                "source": cfg["source"],
                "id": cfg["id"],
                "name": cfg["name"],
                "subtitle": meta.get("updateFrequency") or cfg["subtitle"],
                "cover_url": meta.get("cover") or cov,
                "top_covers": top_covers,
                "accent": [c1, c2],
                "badge": badge,
                "play_count": meta.get("playCount") or "",
                "top_tracks": top3,
            }
        )

    more_charts: list[dict[str, Any]] = []
    for cfg in NETEASE_MORE_CHARTS:
        meta = toplist_meta.get(cfg["id"], {})
        cov_m = meta.get("cover") or ""
        vcid = _SOURCE_PID_TO_COVER_ID.get(("netease", cfg["id"]))
        if vcid and cov_m:
            _VIRTUAL_PLAYLIST_COVERS[vcid] = cov_m
        more_charts.append(
            {
                "source": "netease",
                "id": cfg["id"],
                "name": cfg["name"],
                "subtitle": meta.get("updateFrequency") or cfg["subtitle"],
                "cover_url": cov_m,
                "play_count": meta.get("playCount") or "",
            }
        )
    for cfg, detail_res in [(APPLE_CHARTS[1], apple_us), (APPLE_CHARTS[2], apple_jp)]:
        cov, _, _ = _safe_tracks(detail_res)
        vcid = _SOURCE_PID_TO_COVER_ID.get(("apple", cfg["id"]))
        if vcid and cov:
            _VIRTUAL_PLAYLIST_COVERS[vcid] = cov
        more_charts.append(
            {
                "source": "apple",
                "id": cfg["id"],
                "name": cfg["name"],
                "subtitle": cfg["subtitle"],
                "cover_url": cov,
                "play_count": "",
            }
        )

    result = {
        "featured_charts": featured_charts,
        "more_charts": more_charts,
        "new_songs": new_songs,
        "new_song_areas": NEW_SONG_AREAS,
        "artists": artists,
        "artist_regions": ARTIST_REGIONS,
        "playlists": playlists,
        "playlist_cats": PLAYLIST_CATS,
        "degraded": degraded,
    }
    if degraded:
        return _cache_set("channels_home", result, ttl=30.0)
    return _cache_set("channels_home", result)



def _read_cached_image(fpath: str) -> bytes | None:
    try:
        st = os.stat(fpath)
        if not os.path.isfile(fpath) or st.st_size <= 0:
            return None
        if (time.time() - st.st_mtime) > _IMG_CACHE_MAX_AGE_SEC:
            try:
                os.unlink(fpath)
            except OSError:
                pass
            return None
        with open(fpath, "rb") as fh:
            data = fh.read()
        if data and (time.time() - st.st_mtime) > 1800.0:
            try:
                os.utime(fpath, None)
            except OSError:
                pass
        return data or None
    except OSError:
        return None


def _write_cached_image(fpath: str, data: bytes) -> None:
    os.makedirs(IMG_CACHE_DIR, exist_ok=True)
    tmp = f"{fpath}.{uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, fpath)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    _maybe_prune_img_cache()


def _maybe_prune_img_cache() -> None:
    global _IMG_CACHE_LAST_PRUNE
    now = time.monotonic()
    if now - _IMG_CACHE_LAST_PRUNE < _IMG_CACHE_PRUNE_INTERVAL:
        return
    with _IMG_CACHE_PRUNE_LOCK:
        if time.monotonic() - _IMG_CACHE_LAST_PRUNE < _IMG_CACHE_PRUNE_INTERVAL:
            return
        _IMG_CACHE_LAST_PRUNE = time.monotonic()
    _prune_img_cache()


async def fetch_proxied_image(url: str) -> tuple[bytes, str] | None:
    if not is_allowed_img_url(url):
        return None
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()
    fpath = os.path.join(IMG_CACHE_DIR, h)
    cached = await asyncio.to_thread(_read_cached_image, fpath)
    if cached:
        return cached, _sniff_mime(cached[:16])

    headers = _NETEASE_HEADERS if "126.net" in url else _APPLE_HEADERS
    try:
        client = _get_client()
        r = await client.get(url, headers=headers, follow_redirects=False)
        if r.status_code != 200 or not r.content:
            return None
        data = r.content
        try:
            await asyncio.to_thread(_write_cached_image, fpath, data)
        except OSError:
            pass
        return data, _sniff_mime(data[:16])
    except Exception as exc:
        log.debug("img-proxy fetch failed for %s: %s", url, exc)
        return None


def _sniff_mime(head: bytes) -> str:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


def _prune_img_cache(
    max_files: int = _IMG_CACHE_MAX_FILES,
    max_bytes: int = _IMG_CACHE_MAX_BYTES,
    max_age_sec: int = _IMG_CACHE_MAX_AGE_SEC,
) -> int:
    if not os.path.isdir(IMG_CACHE_DIR):
        return 0
    now = time.time()
    removed = 0
    entries: list[tuple[float, int, str]] = []
    total_bytes = 0
    try:
        with os.scandir(IMG_CACHE_DIR) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if entry.name.endswith(".tmp"):
                        if (now - st.st_mtime) > 3600:
                            os.unlink(entry.path)
                            removed += 1
                        continue
                    if (now - st.st_mtime) > max_age_sec:
                        os.unlink(entry.path)
                        removed += 1
                        continue
                    entries.append((st.st_mtime, st.st_size, entry.path))
                    total_bytes += st.st_size
                except OSError:
                    continue
    except OSError:
        return removed

    target_files = max(1, int(max_files * 0.85))
    target_bytes = max(1, int(max_bytes * 0.85))
    remaining_files = len(entries)
    if remaining_files > max_files or total_bytes > max_bytes:
        entries.sort(key=lambda x: x[0])
        for _, sz, p in entries:
            if remaining_files <= target_files and total_bytes <= target_bytes:
                break
            try:
                os.unlink(p)
                total_bytes -= sz
                remaining_files -= 1
                removed += 1
            except OSError:
                continue
    return removed
