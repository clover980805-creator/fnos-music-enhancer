"""Multi-source online music search, stream proxy, download-to-dir, and tag/cover/lyric enrichment."""

from __future__ import annotations

import asyncio
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import html
import logging
import os
import shutil
import tempfile
import threading
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4
import re
import time
import unicodedata
from typing import Any

import httpx
from mutagen import MutagenError
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from opencc import OpenCC

log = logging.getLogger("online_music")

if not os.path.isabs(os.environ["FNOS_MUSIC_ROOT"]):
    raise ValueError("Use an absolute music directory")
DEFAULT_MUSIC_ROOT = os.path.realpath(os.environ["FNOS_MUSIC_ROOT"])
if DEFAULT_MUSIC_ROOT == "/" or not os.path.isdir(DEFAULT_MUSIC_ROOT):
    raise ValueError("FNOS_MUSIC_ROOT must point to an existing music directory")
STREAM_CACHE_DIR = os.environ.get("FNOS_STREAM_CACHE", "/var/lib/fnos-music-ext/stream_cache")
DEFAULT_SOURCES = ["KuwoMusicClient", "NeteaseMusicClient", "KugouMusicClient"]

_SEARCH_POOL = ThreadPoolExecutor(max_workers=12)
_FAST_SEARCH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="fast-search")
_FAST_RESOLVE_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="kuwo-fast")
_FAST_HTTP_LOCK = threading.Lock()
_FAST_HTTP_CLIENT: httpx.Client | None = None
_KUWO_THREAD_LOCAL = threading.local()
_TRACK_CACHE: dict[str, dict[str, Any]] = {}
_TRACK_CACHE_MAX = 2500
_TRACK_CACHE_TTL_SEC = 900.0
_PREVIEW_META_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_PREVIEW_META_MAX = 5000
_PREVIEW_META_TTL_SEC = 7 * 86400.0
_PREVIEW_META_FILE = Path(STREAM_CACHE_DIR).parent / "preview_meta.json"
_PM_LOCK = threading.Lock()
_PM_TIMER: threading.Timer | None = None
_PM_DIRTY = False


def _load_preview_meta_cache() -> None:
    try:
        if not _PREVIEW_META_FILE.is_file():
            return
        data = json.loads(_PREVIEW_META_FILE.read_text(encoding="utf-8"))
        now = time.time()
        if isinstance(data, dict):
            for k, v in list(data.items())[-_PREVIEW_META_MAX:]:
                if isinstance(k, str) and isinstance(v, list) and len(v) == 2 and isinstance(v[1], dict):
                    ts = float(v[0] or 0)
                    if (now - ts) <= _PREVIEW_META_TTL_SEC:
                        _PREVIEW_META_CACHE[k] = (ts, v[1])
    except Exception:
        log.warning("Failed to load preview_meta cache", exc_info=True)


def flush_preview_meta_cache() -> None:
    global _PM_TIMER, _PM_DIRTY
    with _PM_LOCK:
        if _PM_TIMER is not None:
            _PM_TIMER.cancel()
            _PM_TIMER = None
        if not _PM_DIRTY:
            return
        snap = {k: [ts, meta] for k, (ts, meta) in list(_PREVIEW_META_CACHE.items())[-_PREVIEW_META_MAX:]}
        _PM_DIRTY = False
    try:
        _PREVIEW_META_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile("w", encoding="utf-8", dir=_PREVIEW_META_FILE.parent, delete=False) as fh:
            tmp = Path(fh.name)
            json.dump(snap, fh, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        tmp.replace(_PREVIEW_META_FILE)
    except Exception:
        log.warning("Failed to flush preview_meta cache", exc_info=True)


def _schedule_pm_flush() -> None:
    global _PM_TIMER, _PM_DIRTY
    with _PM_LOCK:
        _PM_DIRTY = True
        if _PM_TIMER is not None and _PM_TIMER.is_alive():
            return
        t = threading.Timer(1.5, flush_preview_meta_cache)
        t.daemon = True
        t.start()
        _PM_TIMER = t


_load_preview_meta_cache()
_INFLIGHT_STREAMS: dict[str, "_StreamDownloadJob"] = {}
_STREAM_DL_SEM_MAP: dict[int, asyncio.Semaphore] = {}
_PREWARM_SEM_MAP: dict[int, asyncio.Semaphore] = {}
_STREAM_HTTP_CLIENT: httpx.AsyncClient | None = None
_SIMPLIFIED_CHINESE = OpenCC("t2s")
_LAST_CACHE_PRUNE = 0.0
_CACHE_PRUNE_LOCK = threading.Lock()
_UNSUPPORTED_AUDIO_EXTS = {
    "mflac", "mflac0", "mgg", "mgg0", "mgg1", "qmc0", "qmc2", "qmc3", "qmcflac",
    "qmcogg", "kgm", "kgma", "kgg", "vpr", "ncm", "kwm", "tm0", "tm2", "tm3", "tm6",
}
_PLAYABLE_AUDIO_EXTS = {"flac", "mp3", "m4a", "mp4", "wav", "ogg", "opus", "aac", "ape", "alac", "wma"}
_IOS_UNSUPPORTED_EXTS = {"ogg", "opus", "ape", "wma"}


def _get_stream_sem(prewarm: bool = False) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    key = id(loop)
    if prewarm:
        sem = _PREWARM_SEM_MAP.get(key)
        if sem is None:
            sem = asyncio.Semaphore(1)
            _PREWARM_SEM_MAP[key] = sem
        return sem
    sem = _STREAM_DL_SEM_MAP.get(key)
    if sem is None:
        sem = asyncio.Semaphore(4)
        _STREAM_DL_SEM_MAP[key] = sem
    return sem


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "").strip()
    return re.sub(r"\s+", " ", cleaned)[:160] or "unknown"


def _copy_acl_and_owner(path: str, ref_dir: str = DEFAULT_MUSIC_ROOT) -> None:
    try:
        owner = os.stat(ref_dir)
        os.chown(path, owner.st_uid, owner.st_gid)
    except OSError:
        pass
    try:
        acl = os.getxattr(ref_dir, "system.trim_acl")
        os.setxattr(path, "system.trim_acl", acl)
    except OSError:
        pass


def ensure_music_dir(target_dir: str, new_subdir: str = "") -> str:
    """Validate and create target music directory under FNOS_MUSIC_ROOT."""
    base = os.path.realpath(target_dir or DEFAULT_MUSIC_ROOT)
    if new_subdir:
        sub = _sanitize_filename(new_subdir).strip(".")
        if sub:
            base = os.path.realpath(os.path.join(base, sub))

    allowed = (DEFAULT_MUSIC_ROOT,)
    if not any(os.path.commonpath((base, root)) == root for root in allowed):
        raise ValueError(f"不允许的目录路径: {target_dir}")

    if not os.path.exists(base):
        os.makedirs(base, mode=0o700, exist_ok=True)
        _copy_acl_and_owner(base, DEFAULT_MUSIC_ROOT)
    elif not os.path.isdir(base):
        raise ValueError(f"目标不是文件夹: {base}")
    return base


def _normalize_url(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        for k in ("url", "flac", "320", "128", "mp3"):
            if val.get(k):
                return str(val[k]).strip()
        for v in val.values():
            if isinstance(v, str) and v.startswith("http"):
                return v.strip()
    if isinstance(val, list) and val:
        return _normalize_url(val[0])
    return ""


def _source_label(src: str) -> str:
    m = {
        "KuwoMusicClient": "酷我",
        "NeteaseMusicClient": "网易云",
        "KugouMusicClient": "酷狗",
        "QQMusicClient": "QQ音乐",
        "MiguMusicClient": "咪咕",
        "QianqianMusicClient": "千千",
    }
    return m.get(src, src.replace("MusicClient", ""))


_RE_CAND_RERECORD = re.compile(r"(Taylor[’']s\s+Version|苏打绿版|鱼丁糸|重录版|Re-?Recorded)", re.IGNORECASE)
_RE_CAND_KARAOKE = re.compile(r"(Karaoke|Instrumental|伴奏|消音|originally\s+performed\s+by|纯音乐版)", re.IGNORECASE)
_RE_CAND_LIVE = re.compile(r"(\bLive\b|演唱会|现场版|巡回|Tour\b|Unplugged)", re.IGNORECASE)
_RE_CAND_REMIX = re.compile(r"(\bRemix\b|\bDJ\b|Mix\b|Speed\s*Up|加速版)", re.IGNORECASE)


def base_song_title(title: str) -> str:
    title = unicodedata.normalize("NFKC", title or "").strip()
    version = r"(?i:remix|remaster|re-?record|version|live|acoustic|instrumental|karaoke|混音|重录|伴奏|现场|演唱会|重制|版)"
    title = re.sub(r"\s*[\(\[][^()\[\]]*" + version + r"[^()\[\]]*[\)\]]", "", title)
    return re.sub(r"\s+[-–—]\s+[^()]*" + version + r"[^()]*$", "", title).strip()


def _match_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "").casefold()
    if re.search(r"[\u3400-\u9fff]", normalized):
        normalized = _SIMPLIFIED_CHINESE.convert(normalized)
    return "".join(c for c in normalized if c.isalnum())


def same_song(left: str, right: str) -> bool:
    a, b = _match_key(base_song_title(left)), _match_key(base_song_title(right))
    return bool(a and a == b)


def artist_matches(left: str, right: str) -> bool:
    split = r"\s*(?:[/,&、，]|\bfeat\.?\s+)\s*"
    a = {_match_key(x) for x in re.split(split, left or "", flags=re.I)} - {""}
    b = {_match_key(x) for x in re.split(split, right or "", flags=re.I)} - {""}
    return bool(a & b)


def classify_online_candidate(
    song: str, singers: str, album: str, target_title: str = "", target_artist: str = ""
) -> tuple[str, str, str, int]:
    """Classify an online search candidate as likely original vs derivative version."""
    if target_title and not same_song(song, target_title):
        return ("different_song", "不同歌曲", "歌名与比对曲目不同", -10)
    combined = f"{song} {album}"
    if _RE_CAND_KARAOKE.search(combined):
        return ("karaoke", "伴奏 / Karaoke", "标题或专辑含 Karaoke / 伴奏 / 翻配标识", 1)
    if _RE_CAND_RERECORD.search(combined):
        return ("rerecord", "重录版", "标题或专辑含重录版本标识", 2)
    if _RE_CAND_LIVE.search(combined):
        return ("live", "现场 Live", "标题或专辑含演唱会 / Live 标识", 3)
    if _RE_CAND_REMIX.search(combined):
        return ("remix", "混音 / Remix", "标题或专辑含 Remix / 混音标识", 3)

    if re.search(r"\bacoustic\b|\bremaster(?:ed)?\b|track by track|\bslowed\b|不插电|重制版", combined, re.I):
        return ("alternate", "其他版本", "标题或专辑含不插电、重制等版本标识", 3)

    if not target_title:
        return ("", "", "", 0)
    if target_artist and not artist_matches(singers, target_artist):
        return ("cover", "同名作品 / 演唱者不同", "请试听确认是否为同一首作品", 2)

    reasons = ["标题与专辑无衍生/重录/伴奏后缀"]
    if album:
        reasons.append(f"收录专辑《{album}》")
    return ("original_likely", "推荐原版", " · ".join(reasons), 10)


def _song_info_to_entry(src: str, idx: int, it: Any, target_title: str = "", target_artist: str = "") -> dict[str, Any] | None:
    url = _normalize_url(getattr(it, "download_url", ""))
    if not url:
        return None
    song = str(getattr(it, "song_name", "") or "").strip()
    singers = str(getattr(it, "singers", "") or "").strip()
    album = str(getattr(it, "album", "") or "").strip()
    ext = str(getattr(it, "ext", "") or "mp3").lower().lstrip(".")
    if not ext or ext in _UNSUPPORTED_AUDIO_EXTS or ext not in _PLAYABLE_AUDIO_EXTS:
        return None
    file_size = str(getattr(it, "file_size", "") or "")
    size_bytes = int(getattr(it, "file_size_bytes", 0) or 0)
    duration = str(getattr(it, "duration", "") or "")
    duration_s = int(getattr(it, "duration_s", 0) or 0)
    lyric = str(getattr(it, "lyric", "") or "")
    cover_url = _normalize_url(getattr(it, "cover_url", ""))
    headers = dict(getattr(it, "default_download_headers", {}) or {})
    cookies = dict(getattr(it, "default_download_cookies", {}) or {})
    raw_id = f"{src}:{song}:{singers}:{album}:{ext}:{url[:80]}:{idx}"
    tid = hashlib.sha1(raw_id.encode("utf-8", errors="ignore")).hexdigest()[:16]

    v_badge, v_label, v_reason, v_score = classify_online_candidate(
        song, singers, album, target_title, target_artist
    )
    return {
        "tid": tid,
        "source": src,
        "source_label": _source_label(src),
        "song_name": song,
        "singers": singers,
        "album": album,
        "ext": ext,
        "is_lossless": ext in ("flac", "wav", "alac", "ape"),
        "file_size": file_size,
        "size_bytes": size_bytes,
        "duration": duration,
        "duration_s": duration_s,
        "has_lyric": bool(lyric and "[" in lyric),
        "cover_url": cover_url,
        "version_badge": v_badge,
        "version_label": v_label,
        "version_reason": v_reason,
        "version_score": v_score,
        "_url": url,
        "_lyric": lyric,
        "_headers": headers,
        "_cookies": cookies,
        "_ts": time.time(),
    }


def _cache_track_entries(entries: list[dict[str, Any]]) -> None:
    now = time.time()
    for tid_k, val in list(_TRACK_CACHE.items()):
        if now - float(val.get("_ts") or 0) > _TRACK_CACHE_TTL_SEC:
            _TRACK_CACHE.pop(tid_k, None)
    for tid_k, (ts, _) in list(_PREVIEW_META_CACHE.items()):
        if now - ts > _PREVIEW_META_TTL_SEC:
            _PREVIEW_META_CACHE.pop(tid_k, None)

    for item in entries:
        tid = item["tid"]
        if not item.get("_ts"):
            item["_ts"] = now
        _TRACK_CACHE.pop(tid, None)
        _TRACK_CACHE[tid] = item
        _PREVIEW_META_CACHE.pop(tid, None)
        _PREVIEW_META_CACHE[tid] = (
            now,
            {
                "song_name": str(item.get("song_name") or ""),
                "singers": str(item.get("singers") or ""),
                "album": str(item.get("album") or ""),
                "ext": str(item.get("ext") or "flac"),
                "cover_url": str(item.get("cover_url") or ""),
                "duration_s": int(item.get("duration_s") or 0),
                "size_bytes": int(item.get("size_bytes") or 0),
            },
        )
    if len(_TRACK_CACHE) > _TRACK_CACHE_MAX:
        for k in list(_TRACK_CACHE.keys())[: len(_TRACK_CACHE) - _TRACK_CACHE_MAX]:
            _TRACK_CACHE.pop(k, None)
    if len(_PREVIEW_META_CACHE) > _PREVIEW_META_MAX:
        for k in list(_PREVIEW_META_CACHE.keys())[: len(_PREVIEW_META_CACHE) - _PREVIEW_META_MAX]:
            _PREVIEW_META_CACHE.pop(k, None)
    _schedule_pm_flush()


def _search_one_source(src: str, keyword: str) -> list[dict[str, Any]]:
    from musicdl.musicdl import MusicClient

    client = MusicClient(
        music_sources=[src],
        requests_overrides={src: {"timeout": 6}},
    )
    res = client.search(keyword)
    items = res.get(src, []) or []
    out: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        entry = _song_info_to_entry(src, idx, it)
        if entry:
            out.append(entry)
    return out


def _get_thread_kuwo_client():
    c = getattr(_KUWO_THREAD_LOCAL, "client", None)
    if c is None:
        from musicdl.modules.sources import kuwo
        c = kuwo.KuwoMusicClient(
            search_size_per_source=5,
            search_size_per_page=5,
            maintain_session=True,
            disable_print=True,
        )
        _KUWO_THREAD_LOCAL.client = c
    return c


def _kuwo_fast_resolve_sync(keyword: str, target_title: str = "", target_artist: str = "") -> list[dict[str, Any]]:
    """Query Kuwo search JSON (~0.3s) and parse ONLY top-ranked candidate(s) instead of 5 serial items."""
    client = _get_thread_kuwo_client()
    overrides = {"timeout": 3.5}
    search_urls = client._constructsearchurls(keyword, {})
    if not search_urls:
        return []
    resp = client.get(search_urls[0], **overrides)
    resp.raise_for_status()
    raw_items = resp.json().get("abslist") or []
    if not raw_items:
        return []

    scored: list[tuple[tuple[int, int, int], int, dict[str, Any]]] = []
    for idx, raw in enumerate(raw_items[:6]):
        song_name = str(raw.get("SONGNAME") or "")
        artist_name = str(raw.get("ARTIST") or "").replace("&", " / ")
        album_name = str(raw.get("ALBUM") or "")
        minfo = f"{raw.get('MINFO') or ''};{raw.get('N_MINFO') or ''}".lower()
        _, _, _, v_score = classify_online_candidate(
            song_name, artist_name, album_name, target_title, target_artist
        )
        has_flac = 1 if "format:flac" in minfo else 0
        scored.append(((v_score, has_flac, -idx), idx, raw))
    scored.sort(reverse=True)

    resolved: list[dict[str, Any]] = []
    for _, idx, raw in scored[:2]:
        try:
            song_info = client._parsewithofficialapiv1(
                search_result=raw,
                song_info_flac=None,
                lossless_quality_is_sufficient=True,
                request_overrides=overrides,
            )
            if not getattr(song_info, "with_valid_download_url", False):
                song_info = client._parsewiththirdpartapis(search_result=raw, request_overrides=overrides)
            if getattr(song_info, "with_valid_download_url", False):
                entry = _song_info_to_entry("KuwoMusicClient", idx, song_info, target_title, target_artist)
                if entry:
                    resolved.append(entry)
                    if entry.get("version_score", 0) >= 3 or not target_title:
                        break
        except Exception:
            continue
    return resolved


def invalidate_cached_track(tid: str) -> None:
    if tid:
        _TRACK_CACHE.pop(tid, None)


def resolve_online_track_fast(
    keyword: str, target_title: str = "", target_artist: str = "", skip_kuwo: bool = False
) -> dict[str, Any]:
    """Low-latency track resolver for playback cold start (~0.8s Kuwo fast path, multi-source fallback)."""
    kw = (keyword or "").strip()
    if not kw:
        return {"keyword": "", "results": [], "errors": []}
    if not skip_kuwo:
        try:
            entries = _kuwo_fast_resolve_sync(kw, target_title, target_artist)
        except Exception:
            entries = []
        if entries:
            _cache_track_entries(entries)
            entries.sort(
                key=lambda x: (
                    x.get("version_score", 0),
                    0 if str(x.get("ext") or "").lower().lstrip(".") in _IOS_UNSUPPORTED_EXTS else 1,
                    1 if x["is_lossless"] else 0,
                    x["size_bytes"],
                ),
                reverse=True,
            )
            pub = [{k: v for k, v in it.items() if not k.startswith("_")} for it in entries]
            return {"keyword": kw, "results": pub, "errors": []}

    return search_online(
        kw,
        ["NeteaseMusicClient", "KugouMusicClient", "KuwoMusicClient"] if skip_kuwo else ["NeteaseMusicClient", "KugouMusicClient"],
        timeout_s=6.0,
        prefer_original=True,
        target_title=target_title,
        target_artist=target_artist,
        settle_after_match=0.5,
        accept_other_matches=True,
    )


async def resolve_online_track_fast_async(
    keyword: str, target_title: str = "", target_artist: str = "", skip_kuwo: bool = False
) -> dict[str, Any]:
    """Run fast track resolution on the pre-warmed Kuwo executor."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _FAST_RESOLVE_POOL,
        resolve_online_track_fast,
        keyword,
        target_title,
        target_artist,
        skip_kuwo,
    )


async def prewarm_online_resolver() -> None:
    """Pre-import Kuwo client and warm thread-local sessions + async HTTP client at startup."""
    _get_stream_http_client()
    loop = asyncio.get_running_loop()
    await asyncio.gather(
        loop.run_in_executor(_FAST_RESOLVE_POOL, _get_thread_kuwo_client),
        loop.run_in_executor(_FAST_RESOLVE_POOL, _get_thread_kuwo_client),
        return_exceptions=True,
    )



def cache_preview_meta_entries(entries: list[dict[str, Any]]) -> None:
    """Cache metadata-only preview entries without polluting _TRACK_CACHE with empty URLs."""
    if not entries:
        return
    now = time.time()
    for tid_k, (ts, _) in list(_PREVIEW_META_CACHE.items()):
        if now - ts > _PREVIEW_META_TTL_SEC:
            _PREVIEW_META_CACHE.pop(tid_k, None)
    for item in entries:
        tid = str(item.get("tid") or "").strip()
        if not tid:
            continue
        _PREVIEW_META_CACHE.pop(tid, None)
        _PREVIEW_META_CACHE[tid] = (
            now,
            {
                "song_name": str(item.get("song_name") or ""),
                "singers": str(item.get("singers") or ""),
                "album": str(item.get("album") or ""),
                "ext": str(item.get("ext") or "mp3"),
                "cover_url": str(item.get("cover_url") or ""),
                "duration_s": int(item.get("duration_s") or 0),
                "size_bytes": int(item.get("size_bytes") or 0),
            },
        )
    if len(_PREVIEW_META_CACHE) > _PREVIEW_META_MAX:
        for k in list(_PREVIEW_META_CACHE.keys())[: len(_PREVIEW_META_CACHE) - _PREVIEW_META_MAX]:
            _PREVIEW_META_CACHE.pop(k, None)
    _schedule_pm_flush()


def _get_fast_http_client() -> httpx.Client:
    global _FAST_HTTP_CLIENT
    with _FAST_HTTP_LOCK:
        if _FAST_HTTP_CLIENT is None or _FAST_HTTP_CLIENT.is_closed:
            _FAST_HTTP_CLIENT = httpx.Client(
                timeout=httpx.Timeout(2.5, connect=1.5),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                headers={"User-Agent": "Mozilla/5.0"},
                follow_redirects=True,
            )
        return _FAST_HTTP_CLIENT


def _parse_kuwo_minfo(minfo_raw: str) -> tuple[str, bool, str, int]:
    """Return (ext, is_lossless, file_size_str, size_bytes) from Kuwo MINFO string."""
    best_flac: tuple[str, int] | None = None
    best_mp3: tuple[int, str, int] | None = None
    for seg in (minfo_raw or "").split(";"):
        if not seg:
            continue
        parts: dict[str, str] = {}
        for kv in seg.split(","):
            if ":" in kv:
                k, v = kv.split(":", 1)
                parts[k.strip().lower()] = v.strip()
        fmt = parts.get("format", "").lower()
        sz_raw = parts.get("size", "")
        sz_bytes = 0
        m = re.match(r"([0-9]+(?:\.[0-9]+)?)\s*([kmg]?b)", sz_raw, re.I)
        if m:
            val = float(m.group(1))
            unit = m.group(2).lower()
            mult = {"b": 1, "kb": 1024, "mb": 1024 * 1024, "gb": 1024 * 1024 * 1024}.get(unit, 1)
            sz_bytes = int(val * mult)
        if fmt == "flac":
            if best_flac is None or sz_bytes > best_flac[1]:
                best_flac = (sz_raw, sz_bytes)
        elif fmt == "mp3":
            try:
                br = int(parts.get("bitrate", "0") or 0)
            except ValueError:
                br = 0
            if best_mp3 is None or (br, sz_bytes) > (best_mp3[0], best_mp3[2]):
                best_mp3 = (br, sz_raw, sz_bytes)
    if best_flac is not None:
        return "flac", True, best_flac[0], best_flac[1]
    if best_mp3 is not None:
        return "mp3", False, best_mp3[1], best_mp3[2]
    return "mp3", False, "", 0


def _norm_fast_dedup_key(song: str, singers: str) -> str:
    def _clean(s: str) -> str:
        s = unicodedata.normalize("NFKC", s or "").lower()
        return re.sub(r"[\s\u3000/_\-·,，、&+]+", "", s)
    return f"{_clean(song)}|{_clean(singers)}"


def _kuwo_search_json(keyword: str, limit: int = 12, timeout_s: float = 2.5) -> list[dict[str, Any]]:
    client = _get_fast_http_client()
    resp = client.get(
        "https://search.kuwo.cn/r.s",
        params={
            "client": "kt",
            "all": keyword,
            "pn": 0,
            "rn": limit,
            "uid": "794762570",
            "ver": "kwplayer_ar_9.2.2.1",
            "vipver": 1,
            "show_copyright_off": 1,
            "newver": 1,
            "ft": "music",
            "cluster": 0,
            "strategy": 2012,
            "encoding": "utf8",
            "rformat": "json",
            "vermerge": 1,
            "mobi": 1,
            "issubtitle": 1,
        },
        timeout=timeout_s,
    )
    resp.raise_for_status()
    raw_items = resp.json().get("abslist") or []
    out: list[dict[str, Any]] = []
    for raw in raw_items[:limit]:
        song = html.unescape(str(raw.get("SONGNAME") or "")).strip()
        if not song:
            continue
        singers = html.unescape(str(raw.get("ARTIST") or "")).replace("&", " / ").strip()
        album = html.unescape(str(raw.get("ALBUM") or "")).strip()
        try:
            dur_s = int(float(raw.get("DURATION") or 0))
        except (TypeError, ValueError):
            dur_s = 0
        minfo = f"{raw.get('MINFO') or ''};{raw.get('N_MINFO') or ''}"
        ext, is_lossless, file_size, size_bytes = _parse_kuwo_minfo(minfo)
        cover_url = _normalize_url(str(raw.get("hts_MVPIC") or ""))
        short_pic = str(raw.get("web_albumpic_short") or "").strip().lstrip("/")
        if not cover_url and short_pic:
            cover_url = f"https://img1.kuwo.cn/star/albumcover/{short_pic}"
        raw_id = f"fast:Kuwo:{raw.get('MUSICRID') or song}:{singers}:{album}"
        tid = hashlib.sha1(raw_id.encode("utf-8", errors="ignore")).hexdigest()[:16]
        out.append({
            "tid": tid,
            "source": "KuwoMusicClient",
            "source_label": _source_label("KuwoMusicClient"),
            "song_name": song,
            "singers": singers,
            "album": album,
            "ext": ext,
            "is_lossless": is_lossless,
            "file_size": file_size,
            "size_bytes": size_bytes,
            "duration": f"{dur_s // 60}:{dur_s % 60:02d}" if dur_s > 0 else "",
            "duration_s": dur_s,
            "has_lyric": True,
            "cover_url": cover_url,
            "version_badge": "",
            "version_label": "",
            "version_reason": "",
            "version_score": 0,
            "_fast_meta_only": True,
        })
    return out


def _netease_search_json(keyword: str, limit: int = 12, timeout_s: float = 2.5) -> list[dict[str, Any]]:
    client = _get_fast_http_client()
    resp = client.get(
        "https://music.163.com/api/cloudsearch/pc",
        params={"s": keyword, "type": 1, "offset": 0, "limit": limit},
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"},
        timeout=timeout_s,
    )
    resp.raise_for_status()
    songs = ((resp.json().get("result") or {}).get("songs")) or []
    out: list[dict[str, Any]] = []
    for raw in songs[:limit]:
        song = str(raw.get("name") or "").strip()
        if not song:
            continue
        ar_names = [str(a.get("name") or "").strip() for a in (raw.get("ar") or []) if a.get("name")]
        singers = " / ".join(ar_names)
        al = raw.get("al") or {}
        album = str(al.get("name") or "").strip()
        cover_url = _normalize_url(str(al.get("picUrl") or ""))
        if cover_url.startswith("http://") and "126.net" in cover_url:
            cover_url = "https://" + cover_url[len("http://"):]
        try:
            dur_s = int(int(raw.get("dt") or 0) // 1000)
        except (TypeError, ValueError):
            dur_s = 0
        raw_id = f"fast:Netease:{raw.get('id') or song}:{singers}:{album}"
        tid = hashlib.sha1(raw_id.encode("utf-8", errors="ignore")).hexdigest()[:16]
        out.append({
            "tid": tid,
            "source": "NeteaseMusicClient",
            "source_label": _source_label("NeteaseMusicClient"),
            "song_name": song,
            "singers": singers,
            "album": album,
            "ext": "mp3",
            "is_lossless": False,
            "file_size": "",
            "size_bytes": 0,
            "duration": f"{dur_s // 60}:{dur_s % 60:02d}" if dur_s > 0 else "",
            "duration_s": dur_s,
            "has_lyric": True,
            "cover_url": cover_url,
            "version_badge": "",
            "version_label": "",
            "version_reason": "",
            "version_score": 0,
            "_fast_meta_only": True,
        })
    return out


def search_online_fast(
    keyword: str,
    timeout_s: float = 2.5,
    limit: int = 15,
    include_netease: bool = True,
) -> dict[str, Any]:
    """Low-latency metadata-only online search (Kuwo + NetEase JSON) isolated from musicdl pool."""
    kw = (keyword or "").strip()
    if not kw:
        return {"keyword": "", "results": [], "errors": []}

    tasks = {"KuwoMusicClient": _FAST_SEARCH_POOL.submit(_kuwo_search_json, kw, limit, min(timeout_s, 2.5))}
    if include_netease:
        tasks["NeteaseMusicClient"] = _FAST_SEARCH_POOL.submit(_netease_search_json, kw, limit, min(timeout_s, 2.5))

    by_src: dict[str, list[dict[str, Any]]] = {}
    errors: list[dict[str, str]] = []
    deadline = time.monotonic() + timeout_s
    pending = {fut: src for src, fut in tasks.items()}
    while pending:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        done, pending_set = wait(set(pending.keys()), timeout=rem, return_when=FIRST_COMPLETED)
        if not done:
            break
        for fut in done:
            src = pending.pop(fut)
            try:
                by_src[src] = fut.result()
            except Exception as exc:
                errors.append({"source": src, "error": str(exc)})
    for fut, src in pending.items():
        fut.cancel()
        errors.append({"source": src, "error": "timeout"})

    kw_rows = by_src.get("KuwoMusicClient") or []
    ne_rows = by_src.get("NeteaseMusicClient") or []

    # Build NetEase cover/album lookup to upgrade Kuwo MV thumbnails to crisp square album art
    ne_by_key: dict[str, dict[str, Any]] = {}
    for nr in ne_rows:
        dk = _norm_fast_dedup_key(nr["song_name"], nr["singers"])
        if dk not in ne_by_key:
            ne_by_key[dk] = nr

    merged: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for kr in kw_rows:
        dk = _norm_fast_dedup_key(kr["song_name"], kr["singers"])
        if dk in seen_keys:
            continue
        seen_keys.add(dk)
        ne_match = ne_by_key.get(dk)
        if ne_match:
            if ne_match.get("cover_url"):
                kr["cover_url"] = ne_match["cover_url"]
            if not kr.get("album") and ne_match.get("album"):
                kr["album"] = ne_match["album"]
            if not kr.get("duration_s") and ne_match.get("duration_s"):
                kr["duration_s"] = ne_match["duration_s"]
                kr["duration"] = ne_match["duration"]
        merged.append(kr)

    for nr in ne_rows:
        dk = _norm_fast_dedup_key(nr["song_name"], nr["singers"])
        if dk in seen_keys:
            continue
        seen_keys.add(dk)
        merged.append(nr)

    merged = merged[:limit]
    cache_preview_meta_entries(merged)
    pub = [{k: v for k, v in it.items() if not k.startswith("_")} for it in merged]
    return {"keyword": kw, "results": pub, "errors": errors}


def search_online(
    keyword: str,
    sources: list[str] | None = None,
    timeout_s: float = 9.0,
    prefer_original: bool = False,
    target_title: str = "",
    target_artist: str = "",
    *,
    settle_after_match: float | None = None,
    accept_other_matches: bool = False,
) -> dict[str, Any]:
    """Search multiple music sources concurrently with strict per-query deadline."""
    kw = (keyword or "").strip()
    if not kw:
        return {"keyword": "", "results": [], "errors": []}

    use_sources = sources or DEFAULT_SOURCES
    futures = {_SEARCH_POOL.submit(_search_one_source, s, kw): s for s in use_sources}
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    deadline = time.monotonic() + timeout_s
    pending = set(futures)
    settled = False
    while pending:
        done, pending = wait(
            pending, timeout=max(0.0, deadline - time.monotonic()), return_when=FIRST_COMPLETED
        )
        if not done:
            break
        for fut in done:
            src = futures[fut]
            try:
                rows = fut.result()
                results.extend(rows)
            except Exception as exc:
                errors.append({"source": src, "error": str(exc)})
        if settle_after_match is not None and not settled and any(
            accept_other_matches or same_song(row["song_name"], target_title) for row in results
        ):
            settled = True
            deadline = min(deadline, time.monotonic() + settle_after_match)
    for fut in pending:
        fut.cancel()
        if not settled:
            errors.append({"source": futures[fut], "error": "timeout"})

    if target_title or target_artist:
        for item in results:
            vb, vl, vr, vs = classify_online_candidate(
                item["song_name"], item["singers"], item["album"], target_title, target_artist
            )
            item["version_badge"] = vb
            item["version_label"] = vl
            item["version_reason"] = vr
            item["version_score"] = vs

    _cache_track_entries(results)

    if prefer_original:
        results.sort(
            key=lambda x: (
                x.get("version_score", 0),
                0 if str(x.get("ext") or "").lower().lstrip(".") in _IOS_UNSUPPORTED_EXTS else 1,
                1 if x["is_lossless"] else 0,
                1 if x["cover_url"] else 0,
                1 if x["has_lyric"] else 0,
                x["size_bytes"],
            ),
            reverse=True,
        )
    else:
        results.sort(
            key=lambda x: (
                1 if x.get("version_badge") == "original_likely" else 0,
                0 if str(x.get("ext") or "").lower().lstrip(".") in _IOS_UNSUPPORTED_EXTS else 1,
                1 if x["is_lossless"] else 0,
                1 if x["has_lyric"] else 0,
                x["size_bytes"],
            ),
            reverse=True,
        )

    public_results = [
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in results
    ]
    return {"keyword": kw, "results": public_results, "errors": errors}



_SIMILAR_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SIMILAR_CACHE_MAX = 64
_SIMILAR_CACHE_TTL_SEC = 600.0
_SIMILAR_CACHE_LOCK = threading.Lock()
_RE_SIMILAR_NOISE = re.compile(
    r"dj小|dj版|bootleg|串烧|喊麦|广场舞|车载|抖音热歌|慢摇|环绕|\b8d\b|伴奏|karaoke|纯伴奏|铃声",
    re.I,
)
_RE_SIMILAR_NOISE_SOFT = re.compile(
    r"喊麦|广场舞|车载|抖音热歌|伴奏|karaoke|纯伴奏|铃声",
    re.I,
)
_RE_STRIP_PAREN_SUFFIX = re.compile(
    r"\s*[\(\[（【][^\)\]）】]*(?:live|现场|remix|dj|伴奏|纯音乐|demo|翻唱|cover|version|ver\.|版|remaster|single|edit)[^\)\]）】]*[\)\]）】]",
    re.I,
)


def _similar_cache_get(key: str) -> dict[str, Any] | None:
    with _SIMILAR_CACHE_LOCK:
        hit = _SIMILAR_CACHE.pop(key, None)
        if not hit:
            return None
        ts, data = hit
        if time.time() - ts > _SIMILAR_CACHE_TTL_SEC:
            return None
        _SIMILAR_CACHE[key] = hit
        return data


def _similar_cache_set(key: str, data: dict[str, Any]) -> None:
    with _SIMILAR_CACHE_LOCK:
        _SIMILAR_CACHE.pop(key, None)
        _SIMILAR_CACHE[key] = (time.time(), data)
        if len(_SIMILAR_CACHE) > _SIMILAR_CACHE_MAX:
            oldest_k = next(iter(_SIMILAR_CACHE.keys()))
            _SIMILAR_CACHE.pop(oldest_k, None)


def _netease_item_to_preview(raw: dict[str, Any], reason: str, match_source: str) -> dict[str, Any] | None:
    song = str(raw.get("name") or "").strip()
    if not song:
        return None
    ar_list = raw.get("ar") or raw.get("artists") or []
    ar_names = [str(a.get("name") or "").strip() for a in ar_list if isinstance(a, dict) and a.get("name")]
    singers = " / ".join(ar_names)
    al = raw.get("al") or raw.get("album") or {}
    album = str(al.get("name") or "").strip() if isinstance(al, dict) else ""
    cover_url = _normalize_url(str((al.get("picUrl") if isinstance(al, dict) else "") or ""))
    if cover_url.startswith("http://") and "126.net" in cover_url:
        cover_url = "https://" + cover_url[len("http://"):]
    dur_ms = raw.get("dt")
    if dur_ms is None:
        dur_ms = raw.get("duration")
    try:
        dur_s = int(int(dur_ms or 0) // 1000)
    except (TypeError, ValueError):
        dur_s = 0
    raw_id = f"fast:Netease:{raw.get('id') or song}:{singers}:{album}"
    tid = hashlib.sha1(raw_id.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return {
        "tid": tid,
        "source": "NeteaseMusicClient",
        "source_label": _source_label("NeteaseMusicClient"),
        "song_name": song,
        "singers": singers,
        "album": album,
        "ext": "flac",
        "is_lossless": True,
        "file_size": "",
        "size_bytes": 0,
        "duration": f"{dur_s // 60}:{dur_s % 60:02d}" if dur_s > 0 else "",
        "duration_s": dur_s,
        "has_lyric": True,
        "cover_url": cover_url,
        "version_badge": "",
        "version_label": "",
        "version_reason": "",
        "version_score": 0,
        "reason": reason,
        "match_source": match_source,
        "_fast_meta_only": True,
    }


def _find_netease_seed_id(clean_title: str, primary_artist: str) -> tuple[int | None, str]:
    client = _get_fast_http_client()
    hdrs = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"}
    queries = [f"{clean_title} {primary_artist}".strip()] if primary_artist else []
    if clean_title and clean_title not in queries:
        queries.append(clean_title)
    for q in queries:
        try:
            r = client.get(
                "https://music.163.com/api/cloudsearch/pc",
                params={"s": q, "type": 1, "offset": 0, "limit": 6},
                headers=hdrs,
                timeout=2.5,
            )
            r.raise_for_status()
            songs = ((r.json().get("result") or {}).get("songs")) or []
        except Exception:
            continue
        if not songs:
            continue
        best_id = None
        best_score = -1
        for idx, s in enumerate(songs):
            sn = str(s.get("name") or "")
            sa = " / ".join(str(a.get("name") or "") for a in (s.get("ar") or []) if isinstance(a, dict))
            sc = 0
            if same_song(sn, clean_title):
                sc += 10
            if primary_artist and artist_matches(sa, primary_artist):
                sc += 8
            sc += max(0, 5 - idx)
            if sc > best_score:
                best_score = sc
                best_id = s.get("id")
        if best_id:
            try:
                return int(best_id), q
            except (TypeError, ValueError):
                pass
    return None, ""


def discover_similar_tracks_graph(
    title: str, artist: str, album: str = "", limit: int = 16
) -> dict[str, Any]:
    """Plan A: NetEase simiSong + simiPlaylist co-occurrence graph (~0.6s, zero LLM cost)."""
    src_title = (title or "").strip()
    src_artist = (artist or "").strip()
    if not src_title:
        return {"mode": "graph", "seed": {"title": src_title, "artist": src_artist, "netease_id": None}, "results": [], "playlists": []}

    clean_title = _RE_STRIP_PAREN_SUFFIX.sub("", src_title).strip() or src_title
    primary_artist = re.split(r"[/,&、;+]|\s+feat\.?\s+", src_artist, flags=re.I)[0].strip()
    cache_key = f"graph:{_norm_fast_dedup_key(clean_title, primary_artist)}:{limit}"
    cached = _similar_cache_get(cache_key)
    if cached is not None:
        return cached

    noise_re = _RE_SIMILAR_NOISE_SOFT if re.search(r"\b(?:dj|remix)\b", src_title, re.I) else _RE_SIMILAR_NOISE
    sid, _ = _find_netease_seed_id(clean_title, primary_artist)
    client = _get_fast_http_client()
    hdrs = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"}

    simi_songs: list[dict[str, Any]] = []
    simi_playlists: list[dict[str, Any]] = []
    if sid:
        def _fetch_simi_songs() -> list[dict[str, Any]]:
            r = client.get(f"https://music.163.com/api/v1/discovery/simiSong?songid={sid}", headers=hdrs, timeout=2.5)
            r.raise_for_status()
            return list(r.json().get("songs") or [])

        def _fetch_simi_pls() -> list[dict[str, Any]]:
            r = client.get(f"https://music.163.com/api/discovery/simiPlaylist?songid={sid}", headers=hdrs, timeout=2.5)
            r.raise_for_status()
            return list(r.json().get("playlists") or [])

        f_s = _FAST_SEARCH_POOL.submit(_fetch_simi_songs)
        f_p = _FAST_SEARCH_POOL.submit(_fetch_simi_pls)
        try:
            simi_songs = f_s.result(timeout=3.0)
        except Exception:
            simi_songs = []
        try:
            simi_playlists = f_p.result(timeout=3.0)
        except Exception:
            simi_playlists = []

    top_pls = [p for p in simi_playlists[:3] if p.get("id")]
    pl_meta_out = [{"id": p.get("id"), "name": str(p.get("name") or "")} for p in top_pls]
    pl_tracks_map: list[tuple[str, list[dict[str, Any]]]] = []
    if top_pls:
        def _fetch_pl_detail(pid: Any, pname: str) -> tuple[str, list[dict[str, Any]]]:
            r = client.get(f"https://music.163.com/api/v6/playlist/detail?id={pid}&n=40&s=0", headers=hdrs, timeout=2.5)
            r.raise_for_status()
            tracks = ((r.json().get("playlist") or {}).get("tracks")) or []
            return pname, list(tracks)

        futs = [_FAST_SEARCH_POOL.submit(_fetch_pl_detail, p["id"], str(p.get("name") or "")) for p in top_pls]
        for f in futs:
            try:
                pl_tracks_map.append(f.result(timeout=3.0))
            except Exception:
                continue

    # Score & deduplicate candidates
    cand_map: dict[str, dict[str, Any]] = {}

    def _consider(raw: dict[str, Any], add_score: int, is_direct: bool, pl_name: str = "") -> None:
        sn = str(raw.get("name") or "").strip()
        if not sn:
            return
        if same_song(sn, clean_title) or same_song(sn, src_title):
            return
        ar_list = raw.get("ar") or raw.get("artists") or []
        sa = " / ".join(str(a.get("name") or "").strip() for a in ar_list if isinstance(a, dict) and a.get("name"))
        if noise_re.search(f"{sn} {sa}"):
            return
        dk = _norm_fast_dedup_key(sn, sa)
        if not dk or dk == "|":
            return
        entry = cand_map.get(dk)
        if entry is None:
            cand_map[dk] = {
                "raw": raw,
                "score": add_score,
                "direct": is_direct,
                "pls": [pl_name] if pl_name else [],
                "primary_ar": (str(ar_list[0].get("name") or "") if ar_list and isinstance(ar_list[0], dict) else "").strip().lower(),
            }
        else:
            entry["score"] += add_score
            if is_direct:
                entry["direct"] = True
            if pl_name and pl_name not in entry["pls"]:
                entry["pls"].append(pl_name)
            # Prefer richer object with cover URL
            cur_al = entry["raw"].get("al") or entry["raw"].get("album") or {}
            new_al = raw.get("al") or raw.get("album") or {}
            if (not cur_al.get("picUrl")) and isinstance(new_al, dict) and new_al.get("picUrl"):
                entry["raw"] = raw

    for idx, s in enumerate(simi_songs):
        _consider(s, 100 - idx * 3, True)

    for pname, trs in pl_tracks_map:
        for pos, tr in enumerate(trs):
            _consider(tr, 40 + max(0, 30 - pos), False, pl_name=pname)

    ranked = sorted(cand_map.values(), key=lambda x: x["score"], reverse=True)
    picked_raw: list[dict[str, Any]] = []
    ar_counts: dict[str, int] = {}
    for item in ranked:
        pa = item["primary_ar"]
        if pa and ar_counts.get(pa, 0) >= 2:
            continue
        if pa:
            ar_counts[pa] = ar_counts.get(pa, 0) + 1
        co_cnt = len(item["pls"])
        if item["direct"]:
            reason = "全网听众同听相似"
        elif co_cnt >= 2:
            reason = f"同时出现在 {co_cnt} 个同风格歌单"
        elif co_cnt == 1 and item["pls"][0]:
            reason = f"收录于相似歌单《{item['pls'][0][:16]}》"
        else:
            reason = "同风格推荐"
        pv = _netease_item_to_preview(item["raw"], reason=reason, match_source="graph")
        if pv:
            picked_raw.append(pv)
        if len(picked_raw) >= limit:
            break

    # Graceful fallback if NetEase graph returned nothing
    if not picked_raw and primary_artist:
        fb = search_online_fast(primary_artist, timeout_s=2.5, limit=max(10, limit))
        for it in fb.get("results") or []:
            if same_song(it.get("song_name", ""), clean_title):
                continue
            ni = dict(it)
            ni["reason"] = "同歌手热门作品"
            ni["match_source"] = "graph"
            ni["_fast_meta_only"] = True
            picked_raw.append(ni)
            if len(picked_raw) >= limit:
                break

    cache_preview_meta_entries(picked_raw)
    pub = [{k: v for k, v in it.items() if not k.startswith("_")} for it in picked_raw]
    out = {
        "mode": "graph",
        "seed": {"title": src_title, "artist": src_artist, "netease_id": sid},
        "results": pub,
        "playlists": pl_meta_out,
    }
    if pub:
        _similar_cache_set(cache_key, out)
    return out


def _extract_json_object(text: str) -> dict[str, Any]:
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S | re.I)
    if m:
        s = m.group(1)
    else:
        l_idx = s.find("{")
        r_idx = s.rfind("}")
        if l_idx >= 0 and r_idx > l_idx:
            s = s[l_idx : r_idx + 1]
    data = json.loads(s)
    if not isinstance(data, dict):
        raise ValueError("AI response is not a JSON object")
    return data


def discover_similar_tracks_ai(
    title: str,
    artist: str,
    album: str = "",
    exclude_titles: list[str] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Optional AI deep discovery via NAS OpenCodex (127.0.0.1:10100) + concurrent source mapping."""
    src_title = (title or "").strip()
    src_artist = (artist or "").strip()
    if not src_title:
        return {"mode": "ai", "model": "", "style_summary": "", "seed": {"title": src_title, "artist": src_artist}, "results": []}

    clean_title = _RE_STRIP_PAREN_SUFFIX.sub("", src_title).strip() or src_title
    primary_artist = re.split(r"[/,&、;+]|\s+feat\.?\s+", src_artist, flags=re.I)[0].strip()
    cache_key = f"ai:{_norm_fast_dedup_key(clean_title, primary_artist)}:{limit}"
    cached = _similar_cache_get(cache_key)
    if cached is not None:
        return cached

    ocx_base = os.getenv("FNOS_AI_BASE", "").rstrip("/")
    if not ocx_base:
        raise ValueError("未配置可选的 FNOS_AI_BASE")
    excl_list = [str(x).strip() for x in (exclude_titles or []) if str(x).strip()][:16]
    excl_note = f"尽量避开这些已展示的歌：{'、'.join(excl_list)}。" if excl_list else ""
    prompt = (
        f"请作为资深乐评人与音乐推荐专家，分析歌曲《{src_title}》- {src_artist}"
        f"{f'（专辑：{album}）' if album else ''} 的曲风、编曲、情绪、节奏与配器特征，"
        f"推荐 {limit} 首风格高度契合、有品味且尽量不重复烂大街榜单的相似歌曲。{excl_note}\n"
        "严格只输出 JSON，不要包含任何多余说明文字，格式如下：\n"
        '{"style_summary":"一句话概括原曲风格特征(<=28字)","tracks":[{"title":"歌名","artist":"歌手","reason":"简短相似理由(<=22字)"}]}'
    )

    candidate_models = ["gpt-6.3-astra--fast"]
    used_model = ""
    raw_content = ""
    last_err = ""

    with httpx.Client(timeout=httpx.Timeout(25.0, connect=3.0)) as ocx:
        def _call_model(mid: str) -> tuple[int, str, str]:
            resp = ocx.post(
                f"{ocx_base}/v1/chat/completions",
                json={
                    "model": mid,
                    "messages": [
                        {"role": "system", "content": "你是一个严谨的音乐推荐引擎，只返回合法 JSON。"},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            if resp.status_code == 200:
                j = resp.json()
                txt = str((((j.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
                return 200, txt, ""
            return resp.status_code, "", resp.text[:300]

        st, txt, err_txt = _call_model(candidate_models[0])
        if st == 200 and txt:
            used_model = candidate_models[0]
            raw_content = txt
        else:
            last_err = f"{candidate_models[0]}: HTTP {st} {err_txt}"
            if st in (400, 404) and "model_not_found" in err_txt:
                try:
                    mr = ocx.get(f"{ocx_base}/v1/models", timeout=4.0)
                    if mr.status_code == 200:
                        ids = [str(x.get("id") or "") for x in (mr.json().get("data") or []) if x.get("id")]
                        fast_ids = [i for i in reversed(ids) if i.endswith("--fast") and i != candidate_models[0]]
                        for mid in fast_ids[:4]:
                            st2, txt2, err2 = _call_model(mid)
                            if st2 == 200 and txt2:
                                used_model = mid
                                raw_content = txt2
                                break
                            last_err = f"{mid}: HTTP {st2} {err2}"
                except Exception as exc:
                    last_err = str(exc)

    if not raw_content:
        raise RuntimeError(f"本地 OpenCodex 暂时不可用（{last_err or 'empty response'}）")

    parsed = _extract_json_object(raw_content)
    style_summary = str(parsed.get("style_summary") or "").strip()
    ai_tracks = [t for t in (parsed.get("tracks") or []) if isinstance(t, dict) and t.get("title")]

    def _map_one(rec: dict[str, Any]) -> dict[str, Any] | None:
        rt = str(rec.get("title") or "").strip()
        ra = str(rec.get("artist") or "").strip()
        reason = str(rec.get("reason") or "AI 曲风契合推荐").strip()
        if not rt or same_song(rt, clean_title) or same_song(rt, src_title):
            return None
        q = f"{rt} {ra}".strip()
        sr = search_online_fast(q, timeout_s=2.5, limit=4, include_netease=True)
        cands = list(sr.get("results") or [])
        if not cands:
            return None
        best = None
        best_sc = -1
        for idx, c in enumerate(cands):
            sc = 0
            if same_song(c.get("song_name", ""), rt):
                sc += 10
            if ra and artist_matches(c.get("singers", ""), ra):
                sc += 8
            if c.get("cover_url"):
                sc += 2
            if c.get("is_lossless"):
                sc += 1
            sc += max(0, 3 - idx)
            if sc > best_sc:
                best_sc = sc
                best = c
        if not best:
            return None
        out_item = dict(best)
        out_item["reason"] = reason
        out_item["match_source"] = "ai"
        out_item["_fast_meta_only"] = True
        return out_item

    futs = [_FAST_SEARCH_POOL.submit(_map_one, rec) for rec in ai_tracks[: max(limit, 10)]]
    mapped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for f in futs:
        try:
            item = f.result(timeout=4.0)
        except Exception:
            item = None
        if not item:
            continue
        if same_song(item.get("song_name", ""), clean_title) or same_song(item.get("song_name", ""), src_title):
            continue
        dk = _norm_fast_dedup_key(item.get("song_name", ""), item.get("singers", ""))
        if dk in seen_keys:
            continue
        seen_keys.add(dk)
        mapped.append(item)
        if len(mapped) >= limit:
            break

    cache_preview_meta_entries(mapped)
    pub = [{k: v for k, v in it.items() if not k.startswith("_")} for it in mapped]
    out = {
        "mode": "ai",
        "model": used_model,
        "style_summary": style_summary,
        "seed": {"title": src_title, "artist": src_artist},
        "results": pub,
    }
    if pub:
        _similar_cache_set(cache_key, out)
    return out


def find_similar_tracks(title: str, artist: str, album: str = "") -> list[dict[str, Any]]:
    """Find similar / same-artist classic tracks online, excluding the source song title."""
    primary_a = re.split(r"[/,&、]", artist or "")[0].strip()
    if not primary_a:
        return []
    res = search_online(
        primary_a,
        sources=["KuwoMusicClient", "NeteaseMusicClient"],
        timeout_s=8.0,
        prefer_original=True,
    )
    out = []
    seen = set()
    for it in res.get("results", []):
        it_clean = re.sub(r"\s*[\(（\[【][^\)）\]】]*[\)）\]】]", "", it.get("song_name", "")).strip().lower()
        if same_song(it.get("song_name", ""), title):
            continue
        if it.get("version_badge") in ("karaoke",):
            continue
        key = (it_clean, it.get("singers", "").lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
        if len(out) >= 8:
            break
    return out


def get_cached_track(tid: str) -> dict[str, Any] | None:
    item = _TRACK_CACHE.pop(tid, None)
    if item is None:
        return None
    if time.time() - float(item.get("_ts") or 0) > _TRACK_CACHE_TTL_SEC:
        return None
    _TRACK_CACHE[tid] = item
    return item


def get_preview_meta(tid: str) -> dict[str, str] | None:
    entry = _PREVIEW_META_CACHE.pop(tid, None)
    if entry is None:
        return None
    ts, meta = entry
    if time.time() - ts > _PREVIEW_META_TTL_SEC:
        return None
    _PREVIEW_META_CACHE[tid] = entry
    return meta


def _touch_cache_file(path: str, min_age_sec: float = 1800.0) -> None:
    try:
        st = os.stat(path)
        if (time.time() - st.st_mtime) > min_age_sec:
            os.utime(path, None)
    except OSError:
        pass


def prune_stream_cache(max_bytes: int = 1_500_000_000, max_age_sec: int = 7 * 86400) -> int:
    """Prune old cached online streams and orphan .part files outside active jobs."""
    if not os.path.isdir(STREAM_CACHE_DIR):
        return 0
    now = time.time()
    active_tids = set(_INFLIGHT_STREAMS.keys())
    removed = 0
    files: list[tuple[float, int, str]] = []
    total_size = 0
    try:
        with os.scandir(STREAM_CACHE_DIR) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    name = entry.name
                    if name.endswith(".part"):
                        tid = name.split(".", 1)[0]
                        if tid not in active_tids and (now - st.st_mtime) > 3600:
                            os.unlink(entry.path)
                            removed += 1
                        continue
                    tid = os.path.splitext(name)[0]
                    ext = os.path.splitext(name)[1].lower().lstrip(".")
                    if ext in _UNSUPPORTED_AUDIO_EXTS:
                        os.unlink(entry.path)
                        removed += 1
                        continue
                    if tid in active_tids:
                        total_size += st.st_size
                        continue
                    if (now - st.st_mtime) > max_age_sec:
                        os.unlink(entry.path)
                        removed += 1
                        continue
                    last_use = max(st.st_atime, st.st_mtime)
                    files.append((last_use, st.st_size, entry.path))
                    total_size += st.st_size
                except OSError:
                    continue
    except OSError:
        return removed

    target_bytes = int(max_bytes * 0.8)
    if total_size > max_bytes:
        files.sort(key=lambda x: x[0])
        for _, sz, fpath in files:
            if total_size <= target_bytes:
                break
            try:
                os.unlink(fpath)
                total_size -= sz
                removed += 1
            except OSError:
                continue
    if removed:
        log.info("Pruned %d files from stream_cache (remaining ~%.1f MB)", removed, total_size / (1024 * 1024))
    return removed


def maybe_prune_stream_cache() -> None:
    global _LAST_CACHE_PRUNE
    now = time.monotonic()
    if now - _LAST_CACHE_PRUNE < 120.0:
        return
    with _CACHE_PRUNE_LOCK:
        if time.monotonic() - _LAST_CACHE_PRUNE < 120.0:
            return
        _LAST_CACHE_PRUNE = time.monotonic()
    threading.Thread(target=prune_stream_cache, daemon=True, name="stream-cache-prune").start()


def _get_stream_http_client() -> httpx.AsyncClient:
    global _STREAM_HTTP_CLIENT
    if _STREAM_HTTP_CLIENT is None or _STREAM_HTTP_CLIENT.is_closed:
        _STREAM_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=6.0, read=20.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
    return _STREAM_HTTP_CLIENT


class _StreamDownloadJob:
    """Shared deduplicated progressive stream downloader backing stream_cache."""

    def __init__(
        self,
        tid: str,
        item: dict[str, Any],
        out_path: str,
        *,
        keep_alive_download: bool = False,
        is_prewarm: bool = False,
    ):
        self.tid = tid
        self.item = item
        self.out_path = out_path
        self.tmp_path = f"{out_path}.{uuid4().hex}.part"
        self.total_bytes: int | None = None
        self.written_bytes: int = 0
        self.headers_ready = asyncio.Event()
        self.cond = asyncio.Condition()
        self.done = False
        self.error: BaseException | None = None
        self.task: asyncio.Task | None = None
        self.active_readers: int = 0
        self.last_reader_at: float = time.monotonic()
        self.keep_alive_download: bool = keep_alive_download
        self.is_prewarm: bool = is_prewarm
        self.aborted_orphan: bool = False

    def acquire_reader(self) -> None:
        self.active_readers += 1
        self.last_reader_at = time.monotonic()

    def release_reader(self) -> None:
        self.active_readers = max(0, self.active_readers - 1)
        self.last_reader_at = time.monotonic()

    async def run(self) -> None:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            **(self.item.get("_headers") or {}),
        }
        client = _get_stream_http_client()
        sem = _get_stream_sem(prewarm=self.is_prewarm)
        completed = False
        try:
            async with sem:
                async with client.stream(
                    "GET",
                    self.item["_url"],
                    headers=headers,
                    cookies=self.item.get("_cookies") or None,
                ) as resp:
                    resp.raise_for_status()
                    cl = resp.headers.get("content-length")
                    if cl and cl.isdigit():
                        self.total_bytes = int(cl)
                        self.item["size_bytes"] = self.total_bytes
                    self.headers_ready.set()
                    fh = open(self.tmp_path, "wb", buffering=0)
                    try:
                        async for chunk in resp.aiter_bytes(131072):
                            if not chunk:
                                continue
                            await asyncio.to_thread(fh.write, chunk)
                            self.written_bytes += len(chunk)
                            async with self.cond:
                                self.cond.notify_all()
                            if (
                                not self.keep_alive_download
                                and not self.is_prewarm
                                and self.active_readers == 0
                                and (time.monotonic() - self.last_reader_at) > 12.0
                                and (
                                    self.total_bytes is None
                                    or self.written_bytes < int(self.total_bytes * 0.75)
                                )
                            ):
                                self.aborted_orphan = True
                                self.error = RuntimeError("stream cancelled: no active readers")
                                log.info("Aborted orphan stream download tid=%s written=%d", self.tid, self.written_bytes)
                                break
                    finally:
                        await asyncio.to_thread(fh.close)
                if not self.aborted_orphan:
                    if self.total_bytes is None:
                        self.total_bytes = self.written_bytes
                        self.item["size_bytes"] = self.total_bytes
                    os.replace(self.tmp_path, self.out_path)
                    completed = True
                    maybe_prune_stream_cache()
        except BaseException as exc:
            self.error = exc
        finally:
            self.done = True
            self.headers_ready.set()
            async with self.cond:
                self.cond.notify_all()
            if not completed:
                Path(self.tmp_path).unlink(missing_ok=True)
            _INFLIGHT_STREAMS.pop(self.tid, None)

    async def wait_first_bytes(self, min_bytes: int = 16384) -> None:
        await self.headers_ready.wait()
        async with self.cond:
            while not self.done and self.written_bytes < min_bytes:
                if self.total_bytes is not None and self.written_bytes >= self.total_bytes:
                    break
                await self.cond.wait()
        if self.error and not os.path.isfile(self.out_path):
            raise self.error

    async def wait_done(self) -> str:
        if self.task:
            await self.task
        if self.error:
            raise self.error
        return self.out_path


def _parse_total_from_content_range(cr: str) -> int:
    m = re.search(r"/(\d+)\s*$", cr or "")
    return int(m.group(1)) if m else 0


_TID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")


def _safe_stream_cache_path(tid: str, ext: str) -> str:
    if not _TID_RE.fullmatch(tid or ""):
        raise ValueError(f"非法的音频缓存 ID: {tid!r}")
    safe_ext = re.sub(r"[^a-zA-Z0-9]+", "", (ext or "mp3").lower()) or "mp3"
    cache_root = os.path.realpath(STREAM_CACHE_DIR)
    out_path = os.path.realpath(os.path.join(cache_root, f"{tid}.{safe_ext}"))
    if os.path.commonpath((out_path, cache_root)) != cache_root:
        raise ValueError(f"非法的音频缓存路径: {tid!r}")
    return out_path


async def probe_online_stream(tid: str) -> dict[str, Any]:
    """Lightweight probe for mobile Range bytes=0-1 / HEAD requests without starting full FLAC download."""
    item = get_cached_track(tid)
    if not item:
        raise KeyError("搜索结果已过期，请重新检索")
    ext = str(item.get("ext") or "mp3").lower().lstrip(".")
    if ext in _UNSUPPORTED_AUDIO_EXTS or ext not in _PLAYABLE_AUDIO_EXTS:
        raise ValueError(f"不支持或加密的音频格式: {ext}")
    out_path = _safe_stream_cache_path(tid, ext)
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 4096:
        _touch_cache_file(out_path)
        sz = os.path.getsize(out_path)
        item["size_bytes"] = sz
        return {"cached_path": out_path, "total": sz, "ext": ext, "item": item, "first_bytes": None, "content_type": ""}
    job = _INFLIGHT_STREAMS.get(tid)
    if job is not None and not job.done and job.total_bytes:
        return {"job": job, "total": job.total_bytes, "ext": ext, "item": item, "first_bytes": None, "content_type": ""}

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        **(item.get("_headers") or {}),
        "Range": "bytes=0-1",
    }
    client = _get_stream_http_client()
    probe_timeout = httpx.Timeout(10.0, connect=5.0, read=6.0)
    total = 0
    first_bytes: bytes | None = None
    content_type = ""
    async with client.stream(
        "GET",
        item["_url"],
        headers=headers,
        cookies=item.get("_cookies") or None,
        timeout=probe_timeout,
    ) as resp:
        if resp.status_code in (405, 416, 501):
            pass
        else:
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "")
            if resp.status_code == 206:
                total = _parse_total_from_content_range(resp.headers.get("content-range", ""))
                buf = bytearray()
                async for chunk in resp.aiter_bytes(16):
                    buf.extend(chunk)
                    if len(buf) >= 2:
                        break
                first_bytes = bytes(buf[:2])
            elif resp.status_code == 200:
                cl = resp.headers.get("content-length", "")
                if cl.isdigit():
                    total = int(cl)
                buf = bytearray()
                async for chunk in resp.aiter_bytes(16):
                    buf.extend(chunk)
                    if len(buf) >= 2:
                        break
                first_bytes = bytes(buf[:2])
    if total <= 0:
        head_headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            **(item.get("_headers") or {}),
        }
        hr = await client.head(
            item["_url"],
            headers=head_headers,
            cookies=item.get("_cookies") or None,
            timeout=probe_timeout,
        )
        if hr.status_code < 400:
            cl = hr.headers.get("content-length", "")
            if cl.isdigit():
                total = int(cl)
            if not content_type:
                content_type = hr.headers.get("content-type", "")
    if total > 0:
        item["size_bytes"] = total
    return {"total": total, "ext": ext, "item": item, "first_bytes": first_bytes, "content_type": content_type}


def _start_stream_job(
    tid: str,
    *,
    keep_alive_download: bool = False,
    is_prewarm: bool = False,
) -> tuple[str | _StreamDownloadJob, dict[str, Any]]:
    item = get_cached_track(tid)
    if not item:
        raise KeyError("搜索结果已过期，请重新检索")
    ext = str(item.get("ext") or "mp3").lower().lstrip(".")
    if ext in _UNSUPPORTED_AUDIO_EXTS or ext not in _PLAYABLE_AUDIO_EXTS:
        raise ValueError(f"不支持或加密的音频格式: {ext}")
    maybe_prune_stream_cache()
    os.makedirs(STREAM_CACHE_DIR, mode=0o700, exist_ok=True)
    out_path = _safe_stream_cache_path(tid, ext)
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 4096:
        _touch_cache_file(out_path)
        return out_path, item
    job = _INFLIGHT_STREAMS.get(tid)
    if job is None or job.done:
        job = _StreamDownloadJob(
            tid,
            item,
            out_path,
            keep_alive_download=keep_alive_download,
            is_prewarm=is_prewarm,
        )
        _INFLIGHT_STREAMS[tid] = job
        job.task = asyncio.create_task(job.run())
    else:
        if keep_alive_download:
            job.keep_alive_download = True
        if not is_prewarm:
            job.is_prewarm = False
    return job, item


async def ensure_stream_started(
    tid: str,
    min_bytes: int = 16384,
    *,
    is_prewarm: bool = False,
) -> tuple[str | _StreamDownloadJob, dict[str, Any]]:
    """Start (or deduplicate) background stream caching and return as soon as headers + first chunk arrive."""
    state, item = _start_stream_job(tid, is_prewarm=is_prewarm)
    if isinstance(state, str):
        return state, item
    await state.wait_first_bytes(min_bytes=min_bytes)
    if os.path.isfile(state.out_path):
        return state.out_path, item
    return state, item


async def ensure_stream_cached(tid: str) -> tuple[str, dict[str, Any]]:
    """Download online track into stream_cache if not yet cached, returning (local_path, meta)."""
    state, item = _start_stream_job(tid, keep_alive_download=True)
    if isinstance(state, str):
        return state, item
    out_path = await state.wait_done()
    return out_path, item


_COVER_META_CACHE: dict[tuple[str, str], tuple[float, dict[str, str] | None]] = {}
_COVER_META_CACHE_TTL = 86400.0
_COVER_META_CACHE_MAX = 512


def _clean_meta_spaces(text: str) -> str:
    return re.sub(r"[\s\u3000]+", " ", text or "").strip()


def _is_placeholder_album(album: str) -> bool:
    s = _clean_meta_spaces(album).casefold()
    return s in ("", "null", "unknown", "未知", "未知专辑", "在线音源", "单曲")


def _embed_tags_and_cover(
    audio_path: str,
    ext: str,
    title: str,
    artist: str,
    album: str,
    cover_bytes: bytes | None,
    *, replace_cover: bool = False,
) -> None:
    try:
        title = _clean_meta_spaces(title)
        artist = _clean_meta_spaces(artist)
        album = _clean_meta_spaces(album)
        e = ext.lower().lstrip(".")
        if e == "flac":
            audio = FLAC(audio_path)
            for tag_key, fallback_val in (("title", title), ("artist", artist), ("album", album)):
                existing_vals = audio.get(tag_key)
                if existing_vals:
                    cleaned_vals = [_clean_meta_spaces(str(v)) for v in existing_vals if _clean_meta_spaces(str(v))]
                    if tag_key == "album" and (not cleaned_vals or _is_placeholder_album(cleaned_vals[0])) and fallback_val and not _is_placeholder_album(fallback_val):
                        audio[tag_key] = [fallback_val]
                    elif cleaned_vals and cleaned_vals != list(existing_vals):
                        audio[tag_key] = cleaned_vals
                elif fallback_val and not (tag_key == "album" and _is_placeholder_album(fallback_val)):
                    audio[tag_key] = [fallback_val]
            if cover_bytes and (replace_cover or not audio.pictures):
                if replace_cover:
                    other = [pic for pic in audio.pictures if pic.type not in (0, 3)]
                    audio.clear_pictures()
                pic = Picture()
                pic.type = 3
                pic.mime = "image/png" if cover_bytes[:4] == b"\x89PNG" else "image/jpeg"
                pic.data = cover_bytes
                audio.add_picture(pic)
                if replace_cover:
                    for picture in other:
                        audio.add_picture(picture)
            audio.save()
        elif e == "mp3":
            audio = MP3(audio_path)
            if audio.tags is None:
                audio.add_tags()
            tags: ID3 = audio.tags  # type: ignore[assignment]
            for frame_id, frame_cls, fallback_val in (
                ("TIT2", TIT2, title),
                ("TPE1", TPE1, artist),
                ("TALB", TALB, album),
            ):
                if frame_id in tags:
                    cur_txt = str(tags[frame_id])
                    cleaned_txt = _clean_meta_spaces(cur_txt)
                    if frame_id == "TALB" and _is_placeholder_album(cleaned_txt) and fallback_val and not _is_placeholder_album(fallback_val):
                        tags[frame_id] = frame_cls(encoding=3, text=fallback_val)
                    elif cleaned_txt and cleaned_txt != cur_txt:
                        tags[frame_id] = frame_cls(encoding=3, text=cleaned_txt)
                elif fallback_val and not (frame_id == "TALB" and _is_placeholder_album(fallback_val)):
                    tags.add(frame_cls(encoding=3, text=fallback_val))
            if cover_bytes and (replace_cover or not tags.getall("APIC")):
                if replace_cover:
                    others = [pic for pic in tags.getall("APIC") if pic.type not in (0, 3)]
                    tags.delall("APIC")
                    for picture in others:
                        tags.add(picture)
                mime = "image/png" if cover_bytes[:4] == b"\x89PNG" else "image/jpeg"
                tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover_bytes))
            audio.save()
        elif e in ("m4a", "mp4"):
            audio = MP4(audio_path)
            for atom_key, fallback_val in (("\xa9nam", title), ("\xa9ART", artist), ("\xa9alb", album)):
                existing_vals = audio.get(atom_key)
                if existing_vals:
                    cleaned_vals = [_clean_meta_spaces(str(v)) for v in existing_vals if _clean_meta_spaces(str(v))]
                    if atom_key == "\xa9alb" and (not cleaned_vals or _is_placeholder_album(cleaned_vals[0])) and fallback_val and not _is_placeholder_album(fallback_val):
                        audio[atom_key] = [fallback_val]
                    elif cleaned_vals and cleaned_vals != list(existing_vals):
                        audio[atom_key] = cleaned_vals
                elif fallback_val and not (atom_key == "\xa9alb" and _is_placeholder_album(fallback_val)):
                    audio[atom_key] = [fallback_val]
            if cover_bytes and (replace_cover or "covr" not in audio):
                fmt = MP4Cover.FORMAT_PNG if cover_bytes[:4] == b"\x89PNG" else MP4Cover.FORMAT_JPEG
                audio["covr"] = [MP4Cover(cover_bytes, imageformat=fmt)]
            audio.save()
    except Exception as exc:
        if replace_cover:
            raise
        log.warning("Tag embedding failed for %s: %s", audio_path, exc)


async def _resolve_download_lyric(item: dict[str, Any], lyric_override: str = "") -> str:
    """Resolve and clean lyrics for downloaded tracks, falling back to LRCLIB when missing."""
    for candidate in (lyric_override, str(item.get("_lyric") or "")):
        if candidate and "[" in candidate:
            cleaned, _ = strip_lyric_ads(candidate)
            final = cleaned.strip()
            if "[" in final:
                return final
    title = str(item.get("song_name") or "").strip()
    artist = str(item.get("singers") or "").strip()
    if title:
        try:
            intl = await asyncio.wait_for(fetch_official_metadata(title, artist), timeout=6.0)
            synced = str(((intl.get("lrclib") or {}).get("synced_lyrics")) or "")
            if synced and "[" in synced:
                cleaned, _ = strip_lyric_ads(synced)
                final = cleaned.strip()
                if "[" in final:
                    return final
        except Exception:
            pass
    return ""


def _artist_aliases(artist: str) -> list[str]:
    clean_a = _clean_meta_spaces(artist)
    out = [clean_a] if clean_a else []
    if "邓紫棋" in clean_a or "鄧紫棋" in clean_a:
        out.extend(["G.E.M.邓紫棋", "G.E.M.", "鄧紫棋", "邓紫棋"])
    if "黄霄云" in clean_a or "黄霄雲" in clean_a:
        out.extend(["黄霄雲", "黄霄云"])
    if "周杰伦" in clean_a or "周杰倫" in clean_a:
        out.extend(["周杰倫", "Jay Chou", "周杰伦"])
    if "林俊杰" in clean_a or "林俊傑" in clean_a:
        out.extend(["林俊傑", "JJ Lin", "林俊杰"])
    return list(dict.fromkeys(x for x in out if x))


def _artist_matches_any(candidate_artist: str, target_artist: str) -> bool:
    if not _clean_meta_spaces(target_artist):
        return True
    return any(artist_matches(candidate_artist, alias) for alias in _artist_aliases(target_artist))


def _clean_album_for_match(album: str) -> str:
    s = _clean_meta_spaces(album)
    if _is_placeholder_album(s):
        return ""
    return re.sub(r"\s*[\(\[（](?:Expanded|Deluxe|Live|第\d+期|Single|EP).*?[\)\]）]", "", s, flags=re.I).strip()


def _album_match_rank(candidate_album: str, target_album: str) -> tuple[bool, bool]:
    """Return (not_exact, not_substr) for sorting candidates so matching album wins."""
    ak = _match_key(_clean_album_for_match(target_album))
    if not ak:
        return (False, False)
    ck = _match_key(_clean_album_for_match(candidate_album))
    if not ck:
        return (True, True)
    return (ck != ak, not (ak in ck or ck in ak))


async def fetch_netease_cover_meta(title: str, artist: str, *, album: str = "") -> dict[str, str] | None:
    """Search NetEase Cloud Music by title + artist + album weighting (song + album search) for exact cover art."""
    clean_t = _clean_meta_spaces(_catalog_song_title(title))
    clean_a = _clean_meta_spaces(artist)
    clean_al = _clean_album_for_match(album)
    if not clean_t:
        return None
    cache_key = (_match_key(clean_t), _match_key(clean_a), _match_key(clean_al))
    now = time.monotonic()
    cached = _COVER_META_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _COVER_META_CACHE_TTL:
        return dict(cached[1]) if cached[1] else None

    first_artist = re.split(r"[/,&、，]|\bfeat\.?\s+", clean_a, flags=re.I)[0].strip()
    queries: list[str] = [f"{clean_t} {first_artist}".strip()]
    if clean_al and _match_key(clean_al) != _match_key(clean_t):
        queries.append(f"{clean_t} {clean_al[:18]}".strip())
    want_live = bool(re.search(r"live|现场|演唱会", f"{title} {album}", re.I))
    result: dict[str, str] | None = None
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            seen_sids: set[Any] = set()
            matched = []
            for q in dict.fromkeys(queries):
                try:
                    r = await client.get(
                        "https://music.163.com/api/cloudsearch/pc",
                        params={"s": q, "type": "1", "offset": "0", "limit": "15"},
                        headers=_NETEASE_ORIGIN_HEADERS,
                    )
                    songs = ((r.json() or {}).get("result") or {}).get("songs") or []
                except Exception:
                    continue
                for s in songs:
                    sid = s.get("id")
                    if sid in seen_sids:
                        continue
                    seen_sids.add(sid)
                    s_name = _clean_meta_spaces(str(s.get("name") or ""))
                    ar_names = [_clean_meta_spaces(str(a.get("name") or "")) for a in (s.get("ar") or []) if a.get("name")]
                    ar_str = " / ".join(ar_names)
                    al = s.get("al") or {}
                    al_name = _clean_meta_spaces(str(al.get("name") or ""))
                    pic_url = str(al.get("picUrl") or "").strip()
                    if not pic_url:
                        continue
                    if not same_song(_catalog_song_title(s_name), clean_t):
                        continue
                    if clean_a and not _artist_matches_any(ar_str, clean_a):
                        continue
                    al_not_exact, al_not_sub = _album_match_rank(al_name, clean_al)
                    exact_title = _match_key(s_name) == _match_key(_clean_meta_spaces(title))
                    is_deriv = bool(
                        _RE_CAND_KARAOKE.search(f"{s_name} {al_name}")
                        or (not want_live and _RE_CAND_LIVE.search(f"{s_name} {al_name}"))
                        or _RE_CAND_REMIX.search(f"{s_name} {al_name}")
                        or _RE_CAND_RERECORD.search(f"{s_name} {al_name}")
                    )
                    al_matches_title = same_song(_catalog_song_title(al_name), clean_t)
                    is_compilation = bool(re.search(r"(best|memorial|anniversary|collection|精选|合集|soundtrack|ost)", al_name, re.I))
                    matched.append((
                        (al_not_exact, al_not_sub, is_deriv, not exact_title, not al_matches_title, is_compilation, int(s.get("publishTime") or 9999999999999)),
                        {
                            "source": "NetEase",
                            "track_name": s_name,
                            "artist_name": ar_str,
                            "album_name": al_name,
                            "cover_url": _normalize_url(pic_url).replace("http://", "https://", 1),
                        },
                    ))
            # Album search fallback when song search didn't yield an exact/substring album hit
            if clean_al and (not matched or (matched and min(m[0][1] for m in matched))):
                try:
                    ar = await client.get(
                        "https://music.163.com/api/cloudsearch/pc",
                        params={"s": f"{clean_al} {first_artist}".strip(), "type": "10", "offset": "0", "limit": "8"},
                        headers=_NETEASE_ORIGIN_HEADERS,
                    )
                    albums = ((ar.json() or {}).get("result") or {}).get("albums") or []
                    for al in albums:
                        pic_url = str(al.get("picUrl") or "").strip()
                        al_name = _clean_meta_spaces(str(al.get("name") or ""))
                        ar_name = _clean_meta_spaces(str((al.get("artist") or {}).get("name") or ""))
                        if not pic_url or (clean_a and not _artist_matches_any(ar_name, clean_a)):
                            continue
                        al_not_exact, al_not_sub = _album_match_rank(al_name, clean_al)
                        if not al_not_sub:
                            matched.append((
                                (al_not_exact, al_not_sub, False, False, False, False, int(al.get("publishTime") or 9999999999999)),
                                {
                                    "source": "NetEase",
                                    "track_name": clean_t,
                                    "artist_name": ar_name,
                                    "album_name": al_name,
                                    "cover_url": _normalize_url(pic_url).replace("http://", "https://", 1),
                                },
                            ))
                except Exception:
                    pass
            if matched:
                matched.sort(key=lambda pair: pair[0])
                result = matched[0][1]
    except Exception:
        result = None

    if len(_COVER_META_CACHE) >= _COVER_META_CACHE_MAX:
        oldest = min(_COVER_META_CACHE.items(), key=lambda kv: kv[1][0])[0]
        _COVER_META_CACHE.pop(oldest, None)
    _COVER_META_CACHE[cache_key] = (now, dict(result) if result else None)
    return result


async def resolve_cover_by_title_artist(
    title: str,
    artist: str,
    *,
    album: str = "",
    existing_cover_url: str = "",
    min_dim: int = 300,
) -> tuple[bytes | None, str, str]:
    """Fetch square album artwork matching title + artist (+ album weighting): source URL -> iTunes -> NetEase."""
    seen: set[str] = set()
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        async def _try_url(url: str, al: str, source: str) -> tuple[bytes | None, str, str]:
            u = _normalize_url(url)
            if not u or u in seen:
                return None, "", ""
            seen.add(u)
            try:
                r = await client.get(u, headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code != 200 or len(r.content) <= 512:
                    return None, "", ""
                w, h = _extract_img_dims(r.content)
                if not w or not h or min(w, h) < min_dim or abs(w - h) > max(w, h) * 0.2:
                    return None, "", ""
                return r.content, _clean_meta_spaces(al), source
            except Exception:
                return None, "", ""

        if existing_cover_url:
            hit = await _try_url(existing_cover_url, "", "Source")
            if hit[0]:
                return hit

        if title:
            try:
                it_meta = (await asyncio.wait_for(
                    fetch_official_metadata(title, artist, album=album, cover_only=True), timeout=5.0
                )).get("itunes") or {}
            except Exception:
                it_meta = {}
            if it_meta.get("cover_url"):
                hit = await _try_url(str(it_meta["cover_url"]), str(it_meta.get("album_name") or ""), str(it_meta.get("source") or "iTunes"))
                if hit[0]:
                    return hit

            try:
                ne_meta = await asyncio.wait_for(fetch_netease_cover_meta(title, artist, album=album), timeout=5.0)
            except Exception:
                ne_meta = None
            if ne_meta and ne_meta.get("cover_url"):
                hit = await _try_url(str(ne_meta["cover_url"]), str(ne_meta.get("album_name") or ""), "NetEase")
                if hit[0]:
                    return hit

    return None, "", ""


async def stage_online_download(tid: str, *, lyric_override: str = "") -> dict[str, Any]:
    """Resolve/cache online audio, cover (auto-scraped by title+artist+album when missing), and lyrics outside library_write_lock."""
    cached_path, item = await ensure_stream_cached(tid)
    ext = str(item.get("ext") or "mp3").lower().lstrip(".")
    if ext in _UNSUPPORTED_AUDIO_EXTS or ext not in _PLAYABLE_AUDIO_EXTS:
        raise ValueError(f"不支持或加密的音频格式: {ext}")

    title = _clean_meta_spaces(str(item.get("song_name") or ""))
    artist = _clean_meta_spaces(str(item.get("singers") or ""))
    album = _clean_meta_spaces(str(item.get("album") or ""))
    (cover_bytes, scraped_album, cover_source), resolved_lyric = await asyncio.gather(
        resolve_cover_by_title_artist(title, artist, album=album, existing_cover_url=str(item.get("cover_url") or "")),
        _resolve_download_lyric(item, lyric_override=lyric_override),
    )
    if cover_bytes and cover_source:
        log.info("AUTO_SCRAPE_COVER %s - %s via %s (%d bytes)", artist, title, cover_source, len(cover_bytes))
    return {
        "cached_path": cached_path,
        "item": item,
        "ext": ext,
        "cover_bytes": cover_bytes,
        "scraped_album": scraped_album,
        "cover_source": cover_source,
        "lyric": resolved_lyric,
    }


async def publish_staged_download(
    staged: dict[str, Any],
    target_dir: str = DEFAULT_MUSIC_ROOT,
    new_subdir: str = "",
    custom_name: str = "",
) -> dict[str, Any]:
    """Publish a staged download into target_dir (call under library_write_lock)."""
    dest_dir = ensure_music_dir(target_dir, new_subdir)
    item = staged["item"]
    if staged.get("scraped_album") and _is_placeholder_album(str(item.get("album") or "")):
        item = {**item, "album": staged["scraped_album"]}
    ext = staged["ext"]
    base_name = _sanitize_filename(
        custom_name
        or (f"{item['singers']} - {item['song_name']}" if item["singers"] else item["song_name"])
    )
    audio_dest, lrc_dest = await asyncio.to_thread(
        _publish_download,
        dest_dir,
        staged["cached_path"],
        item,
        base_name,
        ext,
        staged.get("cover_bytes"),
        str(staged.get("lyric") or ""),
    )
    return {
        "ok": True,
        "audio_path": audio_dest,
        "lrc_path": lrc_dest,
        "size": os.path.getsize(audio_dest),
        "dir": dest_dir,
        "title": item["song_name"],
        "artist": item["singers"],
    }


async def download_to_directory(
    tid: str,
    target_dir: str = DEFAULT_MUSIC_ROOT,
    new_subdir: str = "",
    custom_name: str = "",
    *,
    lyric_override: str = "",
) -> dict[str, Any]:
    """Download an online track + .lrc + embedded cover into target_dir."""
    ensure_music_dir(target_dir, new_subdir)
    staged = await stage_online_download(tid, lyric_override=lyric_override)
    return await publish_staged_download(staged, target_dir, new_subdir, custom_name)


def _atomic_publish_via_fnospart(src_file: str, dst_file: str, ref_dir: str) -> None:
    """Copy staged file into ref_dir as .fnospart (ignored by trim.music) then atomically replace dst_file."""
    part_path = os.path.join(os.path.dirname(dst_file), f".{uuid4().hex}.fnospart")
    try:
        shutil.copyfile(src_file, part_path)
        os.chmod(part_path, 0o700)
        _copy_acl_and_owner(part_path, ref_dir)
        os.replace(part_path, dst_file)
    except BaseException:
        try:
            os.unlink(part_path)
        except OSError:
            pass
        raise


def _publish_download(
    directory: str,
    cached_path: str,
    item: dict[str, Any],
    basename: str,
    ext: str,
    cover: bytes | None,
    lyric_override: str = "",
) -> tuple[str, str]:
    """Validate audio readability, stage outside watched music dirs, copy via .fnospart, then atomically publish."""
    from mutagen import File as MutagenFile

    with tempfile.TemporaryDirectory(prefix="fnos-dl-") as work:
        staged_audio = os.path.join(work, f"track.{ext}")
        shutil.copyfile(cached_path, staged_audio)
        media = None
        try:
            media = MutagenFile(staged_audio)
        except MutagenError:
            media = None
        if media is None or not getattr(getattr(media, "info", None), "length", 0):
            try:
                if os.path.isfile(cached_path):
                    os.unlink(cached_path)
            except OSError:
                pass
            raise ValueError("下载到的音源文件无效或已损坏，请换源或重试")
        _embed_tags_and_cover(staged_audio, ext, item["song_name"], item["singers"], item["album"], cover)

        raw_lyric = lyric_override or (item.get("_lyric") or "")
        cleaned_lyric, _ = strip_lyric_ads(raw_lyric)
        lyric = cleaned_lyric.strip()
        staged_lrc = os.path.join(work, "track.lrc")
        has_lyrics = "[" in lyric
        if has_lyrics:
            Path(staged_lrc).write_text(lyric, encoding="utf-8")

        with os.scandir(directory) as entries:
            used_stems = {os.path.splitext(entry.name)[0].casefold() for entry in entries}
        source_basename = f"{basename} [{item['source_label']}]"
        for number in range(1000):
            if number == 0:
                name = basename
            else:
                name = source_basename if number == 1 else f"{source_basename} [{number}]"
            if name.casefold() in used_stems:
                continue
            stem = os.path.join(directory, name)
            audio = f"{stem}.{ext}"
            lrc = f"{stem}.lrc"
            if os.path.lexists(audio) or os.path.lexists(lrc):
                continue

            _atomic_publish_via_fnospart(staged_audio, audio, directory)
            if has_lyrics:
                try:
                    _atomic_publish_via_fnospart(staged_lrc, lrc, directory)
                except Exception:
                    os.unlink(audio)
                    raise
            return audio, lrc if has_lyrics else ""
    raise FileExistsError("未找到可用的下载文件名")


_INTL_HEADERS = {
    "User-Agent": "fnos-music-ext/1.0 (https://github.com/clover980805-creator/fnos-music-enhancer; Apple/LRCLIB/MusicBrainz)",
}
_NETEASE_ORIGIN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://music.163.com/",
}
ORIGIN_CACHE_FILE = os.environ.get(
    "FNOS_MUSIC_ORIGIN_CACHE", "/var/lib/fnos-music-ext/origin_cache.json"
)
_ORIGIN_TTL_SEC = 30 * 86400
_ORIGIN_CACHE_MAX = 10000
_ORIGIN_CACHE_LOCK = threading.Lock()


def _load_origin_cache_unlocked(path: str = ORIGIN_CACHE_FILE) -> dict[str, dict[str, Any]]:
    import json as _json

    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = _json.load(fh)
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def _prune_and_save_origin_cache(updates: dict[str, dict[str, Any]], now: float) -> dict[str, dict[str, Any]]:
    import json as _json

    with _ORIGIN_CACHE_LOCK:
        merged = _load_origin_cache_unlocked(ORIGIN_CACHE_FILE)
        merged.update(updates)
        pruned: dict[str, dict[str, Any]] = {
            str(k): v
            for k, v in merged.items()
            if isinstance(v, dict) and (now - float(v.get("ts", 0))) <= _ORIGIN_TTL_SEC
        }
        if len(pruned) > _ORIGIN_CACHE_MAX:
            top_items = sorted(
                pruned.items(),
                key=lambda kv: float(kv[1].get("ts", 0)),
                reverse=True,
            )[:_ORIGIN_CACHE_MAX]
            pruned = dict(top_items)
        tmp = f"{ORIGIN_CACHE_FILE}.{uuid4().hex}.tmp"
        try:
            os.makedirs(os.path.dirname(ORIGIN_CACHE_FILE), mode=0o700, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                _json.dump(pruned, fh, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, ORIGIN_CACHE_FILE)
        except OSError:
            pass
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return pruned


async def verify_tracks_origin_netease(tracks: list[dict[str, Any]], force: bool = False) -> dict[str, dict[str, Any]]:
    """Query NetEase Cloud Music official originCoverType & originSongSimpleData with persistent disk cache."""
    with _ORIGIN_CACHE_LOCK:
        cache = _load_origin_cache_unlocked(ORIGIN_CACHE_FILE)

    now = time.time()
    todo = [
        t for t in tracks
        if t.get("guid") and (
            force
            or t["guid"] not in cache
            or (now - float(cache[t["guid"]].get("ts", 0))) > _ORIGIN_TTL_SEC
        )
    ]
    if not todo:
        return cache

    sem = asyncio.Semaphore(6)
    updates: dict[str, dict[str, Any]] = {}

    async with httpx.AsyncClient(timeout=7.0, follow_redirects=True) as client:
        async def _check_one(t: dict[str, Any]) -> None:
            guid = t["guid"]
            title = str(t.get("title") or "").strip()
            artist = str(t.get("artist_str") or t.get("artist") or "").strip()
            first_a = re.split(r"[/,&、]", artist)[0].strip()
            q = f"{title} {first_a}".strip()
            if not q:
                return
            async with sem:
                try:
                    r = await client.get(
                        "https://music.163.com/api/cloudsearch/pc",
                        params={"s": q, "type": "1", "limit": "3"},
                        headers=_NETEASE_ORIGIN_HEADERS,
                    )
                    songs = ((r.json() or {}).get("result") or {}).get("songs") or []
                    if songs:
                        s0 = songs[0]
                        orig = s0.get("originSongSimpleData") or {}
                        entry = {
                            "origin_cover_type": int(s0.get("originCoverType") or 0),
                            "original_song": str(orig.get("name") or ""),
                            "original_artists": [
                                str(x.get("name") or "")
                                for x in (orig.get("artists") or [])
                                if x.get("name")
                            ],
                            "matched_name": str(s0.get("name") or ""),
                            "ts": now,
                        }
                    else:
                        entry = {
                            "origin_cover_type": 0,
                            "original_song": "",
                            "original_artists": [],
                            "matched_name": "",
                            "ts": now,
                        }
                    updates[guid] = entry
                    cache[guid] = entry
                except Exception:
                    pass

        await asyncio.gather(*(_check_one(t) for t in todo[:40]))

    if updates:
        return await asyncio.to_thread(_prune_and_save_origin_cache, updates, now)
    return cache


def _detect_itunes_regions(title: str, artist: str) -> list[str]:
    text = f"{title} {artist}"
    if re.search(r"[\u3040-\u30ff]", text):
        return ["jp", "us", "cn"]
    if re.search(r"[\uac00-\ud7af]", text):
        return ["kr", "us", "jp"]
    if re.search(r"[\u4e00-\u9fff]", text):
        return ["hk", "tw", "cn", "us", "jp"]
    return ["us", "hk", "jp", "kr"]


def _catalog_song_title(title: str) -> str:
    title = base_song_title(title)
    return re.sub(r"\s*[（(][^()（）]*(?:电影|電影|电视剧|電視劇)[^()（）]*(?:主题曲|主題曲|插曲|片尾曲)[^()（）]*[）)]\s*$", "", title).strip()


async def fetch_official_metadata(title: str, artist: str, *, album: str = "", cover_only: bool = False) -> dict[str, Any]:
    """Look up matched release art (album-weighted across HK/TW/CN/US) and, when needed, lyrics and release metadata."""
    clean_t = _catalog_song_title(title)
    clean_al = _clean_album_for_match(album)
    first_artist = re.split(r"[/,&、]", artist or "")[0].strip()

    async def _query_itunes(client: httpx.AsyncClient) -> dict[str, Any] | None:
        regions = _detect_itunes_regions(clean_t, first_artist)
        term = f"{clean_t} {first_artist}".strip()
        want_live = bool(re.search(r"live|现场|演唱会", f"{title} {album}", re.I))
        for cc in regions:
            try:
                r = await client.get(
                    "https://itunes.apple.com/search",
                    params={"term": term, "country": cc, "entity": "song", "limit": "15"},
                    headers=_INTL_HEADERS,
                )
                hits = (r.json() or {}).get("results") or []
                hits = [
                    hit for hit in hits
                    if same_song(_catalog_song_title(hit.get("trackName", "")), clean_t)
                    and _artist_matches_any(hit.get("artistName", ""), artist)
                ]
                if hits:
                    def rank(hit):
                        track_name = hit.get("trackName", "")
                        album_name = hit.get("collectionName", "")
                        al_not_exact, al_not_sub = _album_match_rank(album_name, clean_al)
                        exact_version = _match_key(track_name) == _match_key(title)
                        derivative = bool(
                            _RE_CAND_KARAOKE.search(f"{track_name} {album_name}")
                            or (not want_live and _RE_CAND_LIVE.search(f"{track_name} {album_name}"))
                            or _RE_CAND_REMIX.search(f"{track_name} {album_name}")
                            or _RE_CAND_RERECORD.search(f"{track_name} {album_name}")
                        )
                        return (al_not_exact, al_not_sub, not (cover_only and exact_version), derivative, str(hit.get("releaseDate") or "9999"))

                    cover_hits = [hit for hit in hits if hit.get("artworkUrl100")] if cover_only else hits
                    if not cover_hits:
                        continue
                    chosen = min(cover_hits, key=rank)
                    rk = rank(chosen)
                    if cover_only and rk[3] and rk[2]:
                        continue
                    art = str(chosen.get("artworkUrl100") or "").replace("100x100bb", "1200x1200bb")
                    return {
                        "source": f"iTunes {cc.upper()}",
                        "track_name": chosen.get("trackName") or "",
                        "artist_name": chosen.get("artistName") or "",
                        "album_name": chosen.get("collectionName") or "",
                        "release_date": str(chosen.get("releaseDate") or "")[:10],
                        "cover_url": art,
                    }
            except Exception:
                continue
        return None

    async def _query_lrclib(client: httpx.AsyncClient) -> dict[str, Any] | None:
        try:
            r = await client.get(
                "https://lrclib.net/api/search",
                params={"track_name": clean_t, "artist_name": first_artist},
                headers=_INTL_HEADERS,
            )
            arr = r.json()
            if isinstance(arr, list) and arr:
                synced = [x for x in arr if x.get("syncedLyrics")]
                best = synced[0] if synced else arr[0]
                return {
                    "source": "LRCLIB",
                    "synced_lyrics": best.get("syncedLyrics") or "",
                    "plain_lyrics": best.get("plainLyrics") or "",
                    "album_name": best.get("albumName") or "",
                }
        except Exception:
            pass
        return None

    async def _query_musicbrainz(client: httpx.AsyncClient) -> dict[str, Any] | None:
        try:
            q = f'recording:"{clean_t}"'
            if first_artist:
                q += f' AND artist:"{first_artist}"'
            r = await client.get(
                "https://musicbrainz.org/ws/2/recording/",
                params={"query": q, "fmt": "json", "limit": "5"},
                headers=_INTL_HEADERS,
            )
            recs = (r.json() or {}).get("recordings") or []
            recs = [record for record in recs if same_song(record.get("title", ""), clean_t)
                    and (not artist or artist_matches(" / ".join(credit.get("name", "") for credit in record.get("artist-credit", [])), artist))]
            if not recs:
                return None
            # Pick recording with earliest first-release-date (canonical original)
            dated = [x for x in recs if x.get("first-release-date")]
            best = sorted(dated or recs, key=lambda x: str(x.get("first-release-date") or "9999"))[0]
            rels = best.get("releases") or []
            album = rels[0].get("title", "") if rels else ""
            return {
                "source": "MusicBrainz",
                "title": best.get("title") or "",
                "first_release_date": best.get("first-release-date") or "",
                "album_name": album,
                "disambiguation": best.get("disambiguation") or "",
            }
        except Exception:
            return None

    async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
        if cover_only:
            it_res = await _query_itunes(client)
            return {"itunes": it_res}
        it_res, lrc_res, mb_res = await asyncio.gather(
            _query_itunes(client),
            _query_lrclib(client),
            _query_musicbrainz(client),
        )

    return {
        "itunes": it_res,
        "lrclib": lrc_res,
        "musicbrainz": mb_res,
        "canonical_album": (mb_res or {}).get("album_name") or (it_res or {}).get("album_name") or "",
        "canonical_date": (mb_res or {}).get("first_release_date") or (it_res or {}).get("release_date") or "",
        "cover_url": (it_res or {}).get("cover_url") or "",
        "has_synced_lyric": bool((lrc_res or {}).get("synced_lyrics")),
    }


_LYRIC_AD_RE = re.compile(
    r"(qq音乐|酷狗|酷我|网易云音乐|虾米音乐|千千静听|百度音乐|https?://|www\.|公众号|微信号|仅供试听|"
    r"歌词制作|歌词上传|版权所有|未经许可|盗版|下载.*?app|lrc\s*by|更多.*?歌词|欢迎使用)",
    re.IGNORECASE,
)


def strip_lyric_ads(lrc_text: str) -> tuple[str, int]:
    """Remove ad/watermark/URL lines from .lrc content while preserving valid synced lyrics."""
    if not lrc_text:
        return "", 0
    cleaned_lines: list[str] = []
    removed = 0
    for ln in lrc_text.splitlines():
        if _LYRIC_AD_RE.search(ln):
            removed += 1
            continue
        cleaned_lines.append(ln)
    return "\n".join(cleaned_lines).strip() + ("\n" if cleaned_lines else ""), removed


def _extract_img_dims(data: bytes) -> tuple[int, int]:
    import struct as _struct
    if not data or len(data) < 24:
        return (0, 0)
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return _struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i < n - 9:
            if data[i] != 0xFF:
                break
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                h, w = _struct.unpack(">HH", data[i + 5 : i + 9])
                return (w, h)
            ln = _struct.unpack(">H", data[i + 2 : i + 4])[0]
            if ln < 2:
                break
            i += 2 + ln
    return (0, 0)


def _read_cover_dimensions(path: str) -> tuple[int, int]:
    from mutagen import File as MutagenFile

    try:
        audio = MutagenFile(path)
        pictures = getattr(audio, "pictures", [])
        if pictures:
            picture = next((pic for pic in pictures if pic.type == 3), pictures[0])
            return _extract_img_dims(picture.data)
        if audio and audio.tags:
            if hasattr(audio.tags, "getall"):
                pictures = audio.tags.getall("APIC")
                if pictures:
                    picture = next((pic for pic in pictures if pic.type == 3), pictures[0])
                    return _extract_img_dims(picture.data)
            if audio.tags.get("covr"):
                return _extract_img_dims(bytes(audio.tags["covr"][0]))
    except (OSError, ValueError, MutagenError):
        pass
    return (0, 0)


def _read_lrc(path: str) -> str:
    data = Path(path).read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030")


def _write_lrc(path: str, text: str) -> None:
    target_dir = os.path.dirname(path)
    with tempfile.TemporaryDirectory(prefix="fnos-lrc-") as work:
        staged = os.path.join(work, "lyrics.lrc")
        Path(staged).write_text(text, encoding="utf-8")
        _atomic_publish_via_fnospart(staged, path, target_dir)


def _upgrade_cover(path: str, title: str, artist: str, album: str, data: bytes) -> tuple[int, int]:
    w, h = _extract_img_dims(data)
    old_w, old_h = _read_cover_dimensions(path)
    if min(w, h) < 800 or abs(w - h) > max(w, h) * 0.15:
        return (0, 0)
    if old_w and old_h and abs(old_w - old_h) <= max(old_w, old_h) * 0.15 and min(w, h) < min(old_w, old_h):
        return (0, 0)
    if (w, h) == (old_w, old_h):
        return (0, 0)
    directory = os.path.dirname(path)
    ext = os.path.splitext(path)[1]
    with tempfile.TemporaryDirectory(prefix="fnos-cov-") as work:
        staged = os.path.join(work, f"track{ext}")
        shutil.copy2(path, staged)
        _embed_tags_and_cover(staged, ext, title, artist, album, data, replace_cover=True)
        if _read_cover_dimensions(staged) != (w, h):
            raise RuntimeError("写入后封面尺寸校验失败")
        _atomic_publish_via_fnospart(staged, path, directory)
    return (w, h)


def scan_library_upgrades(tracks: list[dict[str, Any]]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    cover_upgradable = 0
    lyric_upgradable = 0

    for t in tracks:
        fpath = t.get("path") or ""
        if not fpath or not os.path.isfile(fpath):
            continue
        w, h = _read_cover_dimensions(fpath)

        if w == 0 or h == 0:
            cov_status = "missing"
            cov_label = "无内嵌封面"
        elif min(w, h) < 800 or abs(w - h) > max(w, h) * 0.15:
            cov_status = "low_res"
            cov_label = f"低清/非方形封面 ({w}×{h})"
        else:
            cov_status = "hd"
            cov_label = f"高清封面 ({w}×{h})"

        lrc_path = os.path.splitext(fpath)[0] + ".lrc"
        lrc_status = "clean"
        lrc_label = "纯净同步歌词"
        ad_sample = ""
        if not os.path.isfile(lrc_path):
            lrc_status = "missing"
            lrc_label = "缺少外挂歌词"
        else:
            try:
                txt = _read_lrc(lrc_path)
                ad_hits = [ln.strip() for ln in txt.splitlines() if _LYRIC_AD_RE.search(ln)]
                if ad_hits:
                    lrc_status = "has_ads"
                    ad_sample = ad_hits[0][:60]
                    lrc_label = f"歌词含广告/水印 ({len(ad_hits)}行)"
                elif not re.search(r"\[\d{1,2}:\d{2}", txt):
                    lrc_status = "unsynced"
                    lrc_label = "缺少滚动时间轴"
            except Exception:
                lrc_status = "missing"
                lrc_label = "歌词读取异常"

        need_cov = cov_status in ("missing", "low_res")
        need_lrc = lrc_status in ("missing", "has_ads", "unsynced")
        if need_cov:
            cover_upgradable += 1
        if need_lrc:
            lyric_upgradable += 1
        if need_cov or need_lrc:
            items.append(
                {
                    "guid": t["guid"],
                    "title": t["title"],
                    "artist": t.get("artist_str") or t.get("artist") or "",
                    "album": t.get("album", ""),
                    "cover_guid": t.get("cover_guid", ""),
                    "file_name": t.get("file_name", ""),
                    "cover_w": w,
                    "cover_h": h,
                    "cover_status": cov_status,
                    "cover_label": cov_label,
                    "lyric_status": lrc_status,
                    "lyric_label": lrc_label,
                    "ad_sample": ad_sample,
                    "need_cover": need_cov,
                    "need_lyric": need_lrc,
                }
            )

    return {
        "total_scanned": len(tracks),
        "upgradable_count": len(items),
        "cover_upgradable_count": cover_upgradable,
        "lyric_upgradable_count": lyric_upgradable,
        "items": items[:150],
    }


async def enrich_local_track(
    file_path: str,
    title: str,
    artist: str,
    need_lyric: bool = True,
    need_cover: bool = True,
    force_lyric: bool = False,
    force_cover: bool = False,
    *,
    album: str = "",
    write_lock: asyncio.Lock | None = None,
) -> dict[str, Any]:
    """Multi-language (EN/JP/KR/ZH) metadata enrichment: album-weighted iTunes + NetEase + clean LRCLIB."""
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"文件不存在: {file_path}")
    wants_cover = need_cover or force_cover
    wants_lyric = need_lyric or force_lyric
    clean_title = _catalog_song_title(title)
    kw = f"{clean_title} {artist}".strip()

    async def search_candidates():
        result = await asyncio.to_thread(search_online, kw, ["KuwoMusicClient", "NeteaseMusicClient"], 8.0)
        return [
            row for row in result["results"]
            if same_song(_catalog_song_title(row["song_name"]), clean_title)
            and _artist_matches_any(row["singers"], artist)
        ]

    candidates = None
    if wants_lyric:
        intl, candidates = await asyncio.gather(
            fetch_official_metadata(title, artist, album=album), search_candidates()
        )
    elif wants_cover:
        intl = await fetch_official_metadata(title, artist, album=album, cover_only=True)
    else:
        intl = {}

    wrote_lrc = False
    wrote_cover = False
    cover_dimensions = (0, 0)
    sources_used: list[str] = []
    cover_error = ""

    lrc_target = os.path.splitext(file_path)[0] + ".lrc"
    if wants_lyric and (force_lyric or not os.path.isfile(lrc_target)):
        raw_lrc = ((intl.get("lrclib") or {}).get("synced_lyrics") or "").strip()
        lrc_src = "LRCLIB" if raw_lrc else ""
        if not raw_lrc:
            for cand in candidates:
                full = get_cached_track(cand["tid"])
                if full and full.get("_lyric") and "[" in full["_lyric"]:
                    raw_lrc = full["_lyric"]
                    lrc_src = cand["source_label"]
                    break
        if raw_lrc:
            cleaned, _ = strip_lyric_ads(raw_lrc)
            if cleaned.strip():
                if write_lock is not None:
                    async with write_lock:
                        await asyncio.to_thread(_write_lrc, lrc_target, cleaned)
                else:
                    await asyncio.to_thread(_write_lrc, lrc_target, cleaned)
                wrote_lrc = True
                if lrc_src:
                    sources_used.append(lrc_src)
        elif os.path.isfile(lrc_target):
            # Fallback: strip ad lines from existing local .lrc in-place
            try:
                existing = _read_lrc(lrc_target)
            except UnicodeError:
                existing = ""
            cleaned, removed = strip_lyric_ads(existing)
            if removed > 0 and cleaned.strip():
                if write_lock is not None:
                    async with write_lock:
                        await asyncio.to_thread(_write_lrc, lrc_target, cleaned)
                else:
                    await asyncio.to_thread(_write_lrc, lrc_target, cleaned)
                wrote_lrc = True
                sources_used.append(f"已清洗{removed}行广告")

    if wants_cover:
        it_info = intl.get("itunes") or {}
        seen_urls = set()

        async def try_cover(client, url, album, source):
            nonlocal cover_error, wrote_cover, cover_dimensions
            if not url or url in seen_urls:
                return
            seen_urls.add(url)
            try:
                response = await client.get(url, headers=_INTL_HEADERS)
                response.raise_for_status()
            except httpx.HTTPError:
                cover_error = "封面来源暂时无法下载"
                return
            w, h = _extract_img_dims(response.content)
            if not w or not h:
                cover_error = "封面来源返回的图片无法读取"
                return
            try:
                if write_lock is not None:
                    async with write_lock:
                        dimensions = await asyncio.to_thread(
                            _upgrade_cover, file_path, title, artist, album, response.content
                        )
                else:
                    dimensions = await asyncio.to_thread(
                        _upgrade_cover, file_path, title, artist, album, response.content
                    )
            except (OSError, RuntimeError, MutagenError):
                log.exception("Failed to write or verify album art")
                cover_error = "封面写入或校验失败"
                return
            if all(dimensions):
                cover_dimensions = dimensions
                wrote_cover = True
                cover_error = ""
                sources_used.append(source)
            else:
                cover_error = f"候选封面未达到升级条件（{w}×{h}）"

        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            await try_cover(client, it_info.get("cover_url"), it_info.get("album_name", ""), it_info.get("source", "iTunes"))
            if not wrote_cover:
                ne_info = await fetch_netease_cover_meta(title, artist, album=album)
                if ne_info:
                    await try_cover(client, ne_info.get("cover_url"), ne_info.get("album_name", ""), ne_info.get("source", "NetEase"))
            if not wrote_cover:
                if candidates is None:
                    candidates = await search_candidates()
                for row in candidates[:5]:
                    await try_cover(client, row.get("cover_url"), row.get("album", ""), row["source_label"])
                    if wrote_cover:
                        break

    return {
        "ok": (not need_cover or wrote_cover) and (not need_lyric or wrote_lrc),
        "cover_dimensions": cover_dimensions,
        "cover_error": "" if not wants_cover or wrote_cover else (cover_error or "未找到匹配的高清封面"),
        "lyric_error": "" if not wants_lyric or wrote_lrc else "未找到可写入的同步歌词",
        "wrote_lyric": wrote_lrc,
        "wrote_cover": wrote_cover,
        "source": " + ".join(sources_used),
        "canonical_album": intl.get("canonical_album", ""),
        "canonical_date": intl.get("canonical_date", ""),
    }


_VOL_USER_RE = re.compile(r"^(/vol\d+)/(\d+)/(.+)$")
_TRASH_RECORD_XATTR = "user.trim-trashbin-record"
_TRIM_ACL_XATTR = "system.trim_acl"


def _move_file_to_fnos_trash(src_path: str) -> str:
    """Move a file into fnOS native System Trash (/.@#local/trash/...)."""
    m = _VOL_USER_RE.match(src_path)
    if not m:
        raise ValueError("文件不在飞牛回收站支持的目录内")
    vol_root, uid_str, rel_path = m.group(1), m.group(2), m.group(3)
    owner_uid = int(uid_str)
    ts = int(time.time())
    user_root = f"{vol_root}/{owner_uid}"
    local_dir = f"{user_root}/.@#local"
    trash_root = f"{local_dir}/trash"
    for d in (local_dir, trash_root):
        if not os.path.isdir(d):
            os.makedirs(d, mode=0o700, exist_ok=True)
            try:
                os.chown(d, 0, 0)
            except OSError:
                pass

    rel_dir = os.path.dirname(rel_path)
    cur_trash = trash_root
    cur_src = user_root
    for part in rel_dir.split("/"):
        if not part or part == ".":
            continue
        cur_trash = os.path.join(cur_trash, part)
        cur_src = os.path.join(cur_src, part)
        if not os.path.isdir(cur_trash):
            os.mkdir(cur_trash, 0o700)
            try:
                if os.path.isdir(cur_src):
                    st = os.stat(cur_src)
                    os.chown(cur_trash, st.st_uid, st.st_gid)
                    try:
                        acl = os.getxattr(cur_src, _TRIM_ACL_XATTR)
                        os.setxattr(cur_trash, _TRIM_ACL_XATTR, acl)
                    except OSError:
                        pass
            except OSError:
                pass
            try:
                os.setxattr(cur_trash, _TRASH_RECORD_XATTR, f"u:{owner_uid},t:{ts}".encode("ascii"))
            except OSError:
                pass

    dst = os.path.join(cur_trash, os.path.basename(rel_path))
    if os.path.exists(dst):
        stem, ext = os.path.splitext(dst)
        dst = f"{stem}_{ts}_{uuid4().hex[:8]}{ext}"
    os.replace(src_path, dst)
    try:
        os.setxattr(dst, _TRASH_RECORD_XATTR, f"u:{owner_uid},t:{ts}".encode("ascii"))
    except OSError:
        pass
    return dst


def _exclusive_lrc(audio):
    stem = os.path.splitext(audio)[0]
    lyric = stem + ".lrc"
    if not os.path.isfile(lyric) or os.path.islink(lyric):
        return False
    with os.scandir(os.path.dirname(audio) or ".") as entries:
        return not any(e.name != os.path.basename(audio) and
                       os.path.splitext(e.name)[0].casefold() == os.path.basename(stem).casefold()
                       and e.name != os.path.basename(lyric) for e in entries)


def delete_local_track_files(file_path: str, permanent: bool = False) -> dict[str, Any]:
    """Delete a local audio file and its companion .lrc (move to fnOS System Trash or unlink)."""
    removed: list[str] = []
    trashed: list[str] = []
    if not file_path:
        return {"ok": False, "error": "empty path"}
    if not os.path.isfile(file_path) or os.path.islink(file_path):
        raise FileNotFoundError("原音频不可用，未改动歌词")
    paths = [file_path]
    if _exclusive_lrc(file_path):
        paths.append(os.path.splitext(file_path)[0] + ".lrc")
    try:
        for path in paths:
            dst = _move_file_to_fnos_trash(path)
            removed.append(path)
            trashed.append(dst)
    except Exception:
        for src, dst in reversed(list(zip(removed, trashed))):
            if dst and not os.path.lexists(src):
                os.replace(dst, src)
        raise
    if permanent:
        for dst in trashed:
            os.unlink(dst)
        trashed.clear()
    return {"ok": len(removed) > 0, "removed": removed, "trashed": trashed, "permanent": permanent}


async def replace_local_track(
    old_file_path: str,
    tid: str,
    target_dir: str = "",
    permanent: bool = False,
    *,
    write_lock: asyncio.Lock | None = None,
) -> dict[str, Any]:
    """Download verified online track first (outside write_lock), then atomically commit replacement."""
    if not old_file_path or not os.path.isfile(old_file_path):
        raise FileNotFoundError(f"原曲目文件不存在: {old_file_path}")

    dest_dir = ensure_music_dir(target_dir or os.path.dirname(old_file_path))
    cached_path, item = await ensure_stream_cached(tid)

    ext = item["ext"] or "mp3"
    base_name = _sanitize_filename(
        f"{item['singers']} - {item['song_name']}" if item["singers"] else item["song_name"]
    )

    cover_bytes, scraped_album, _ = await resolve_cover_by_title_artist(
        _clean_meta_spaces(str(item.get("song_name") or "")),
        _clean_meta_spaces(str(item.get("singers") or "")),
        album=_clean_meta_spaces(str(item.get("album") or "")),
        existing_cover_url=str(item.get("cover_url") or ""),
    )
    if scraped_album and _is_placeholder_album(str(item.get("album") or "")):
        item = {**item, "album": scraped_album}

    lyric = await _resolve_download_lyric(item)
    item = {**item, "_lyric": strip_lyric_ads(lyric or "")[0]}
    if write_lock is not None:
        async with write_lock:
            return await asyncio.to_thread(
                _commit_replacement, old_file_path, dest_dir, cached_path, item, base_name, ext, cover_bytes, permanent
            )
    return await asyncio.to_thread(
        _commit_replacement, old_file_path, dest_dir, cached_path, item, base_name, ext, cover_bytes, permanent
    )


def _commit_replacement(old_path, directory, cached_path, item, basename, ext, cover, permanent):
    from mutagen import File as MutagenFile

    old_paths = [old_path]
    with tempfile.TemporaryDirectory(prefix="fnos-rep-") as work:
        staged = os.path.join(work, f"track.{ext}")
        shutil.copyfile(cached_path, staged)
        media = MutagenFile(staged)
        if media is None or not getattr(media.info, "length", 0):
            raise ValueError("新音源无法读取，已中止替换")
        _embed_tags_and_cover(staged, ext, item["song_name"], item["singers"], item["album"], cover)

        staged_lrc = os.path.join(work, "track.lrc")
        raw_lyric = item.get("_lyric") or ""
        has_lrc = "[" in raw_lyric
        if has_lrc:
            Path(staged_lrc).write_text(raw_lyric, encoding="utf-8")

        if has_lrc and _exclusive_lrc(old_path) and not permanent:
            old_paths.append(os.path.splitext(old_path)[0] + ".lrc")
        published = []
        retired = []
        try:
            with os.scandir(directory) as entries:
                used_stems = {os.path.splitext(entry.name)[0].casefold() for entry in entries}
            for number in range(100):
                name = basename if number == 0 else f"{basename} [{number + 1}]"
                if name.casefold() in used_stems:
                    continue
                stem = os.path.join(directory, name)
                final_audio, final_lrc = f"{stem}.{ext}", f"{stem}.lrc"
                if os.path.lexists(final_audio) or os.path.lexists(final_lrc):
                    continue
                _atomic_publish_via_fnospart(staged, final_audio, directory)
                published.append(final_audio)
                if has_lrc:
                    _atomic_publish_via_fnospart(staged_lrc, final_lrc, directory)
                    published.append(final_lrc)
                break
            else:
                raise FileExistsError("未找到可用的新文件名")

            for old in old_paths:
                if not os.path.isfile(old):
                    if old == old_path:
                        raise FileNotFoundError("原曲目已被移走")
                    continue
                if permanent:
                    backup = os.path.join(os.path.dirname(old), f".{uuid4().hex}.fnospart")
                    os.replace(old, backup)
                else:
                    backup = _move_file_to_fnos_trash(old)
                retired.append((old, backup))
        except Exception:
            for old, backup in reversed(retired):
                os.replace(backup, old)
            for new in published:
                os.unlink(new)
            raise

        if permanent:
            for _, backup in retired:
                try:
                    os.unlink(backup)
                except OSError:
                    log.exception("Unable to remove retired track %s", backup)
        return {
            "ok": True,
            "new_audio_path": final_audio,
            "new_lrc_path": final_lrc if final_lrc in published else "",
            "size": os.path.getsize(final_audio),
        }
