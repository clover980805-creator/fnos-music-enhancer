"""Read-only SQLite index, version analyzer, manual marks, and discovery queries for fnOS trim.music."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any

log = logging.getLogger("music_index")

MUSIC_DB_PATH = os.environ.get(
    "FNOS_MUSIC_DB", "/usr/local/apps/@appdata/trim.music/db/music.db"
)
MARKS_FILE = os.environ.get(
    "FNOS_MUSIC_MARKS", "/var/lib/fnos-music-ext/version_marks.json"
)
ORIGIN_CACHE_FILE = os.environ.get(
    "FNOS_MUSIC_ORIGIN_CACHE", "/var/lib/fnos-music-ext/origin_cache.json"
)

_VERSION_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "rerecord",
        re.compile(r"(Taylor[’']s\s+Version|苏打绿版|鱼丁糸|重录版|Re-?Recorded)", re.IGNORECASE),
        "同歌手重录版",
    ),
    (
        "karaoke",
        re.compile(r"(Karaoke|Instrumental|伴奏|消音|originally\s+performed\s+by|纯音乐版)", re.IGNORECASE),
        "伴奏 / Karaoke 版",
    ),
    (
        "live",
        re.compile(r"(\bLive\b|演唱会|现场版|巡回|Tour\b|Unplugged|Acoustic)", re.IGNORECASE),
        "现场 / Live 版",
    ),
    (
        "remix",
        re.compile(r"(\bRemix\b|\bDJ\b|Mix\b|Speed\s*Up|加速版|翻唱|Cover\b)", re.IGNORECASE),
        "混音 / Remix / 翻唱",
    ),
    (
        "remaster",
        re.compile(r"(Remaster(?:ed)?|重制版|复刻版)", re.IGNORECASE),
        "重制 / 复刻版",
    ),
]


def load_origin_cache(path: str = ORIGIN_CACHE_FILE) -> dict[str, dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _open_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def load_version_marks(path: str = MARKS_FILE) -> dict[str, str]:
    """Load manual per-guid overrides: 'verified' | 'ignored' | 'flagged'."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if v in ("verified", "ignored", "flagged")}
    except Exception:
        pass
    return {}


def save_version_mark(guid: str, mark: str, path: str = MARKS_FILE) -> dict[str, str]:
    marks = load_version_marks(path)
    if mark in ("verified", "ignored", "flagged"):
        marks[guid] = mark
    else:
        marks.pop(guid, None)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(marks, fh, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return marks


def normalize_song_key(title: str, artist: str) -> str:
    clean_t = re.sub(r"\s*[\(（\[【][^\)）\]】]*[\)）\]】]", "", title or "")
    clean_t = re.sub(r"[\s\-_·.,!！?？'’\"“”]+", "", clean_t).lower()
    primary_a = re.split(r"[/,&、]", artist or "")[0]
    primary_a = re.sub(r"\s+", "", primary_a).lower()
    return f"{clean_t}::{primary_a}"


def analyze_track_version(
    track: dict[str, Any],
    dup_counts: dict[str, int],
    marks: dict[str, str],
    origin_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Explainable version analysis combining official NetEase originCoverType + local heuristics."""
    reasons: list[dict[str, str]] = []
    codes: set[str] = set()
    fields = [
        ("标题", track.get("title", "")),
        ("专辑", track.get("album", "")),
        ("文件名", track.get("file_name", "")),
    ]
    for code, pat, label in _VERSION_RULES:
        matched_hits = []
        for field_name, val in fields:
            m = pat.search(val or "")
            if m:
                matched_hits.append(f"{field_name}含「{m.group(0)}」")
        if matched_hits:
            codes.add(code)
            reasons.append({
                "code": code,
                "label": label,
                "detail": "，".join(matched_hits),
            })

    skey = normalize_song_key(track.get("title", ""), track.get("artist_str", ""))
    dup_cnt = dup_counts.get(skey, 1)
    if dup_cnt > 1 and track.get("title"):
        codes.add("duplicate")
        reasons.append({
            "code": "duplicate",
            "label": "库内存在多版本",
            "detail": f"同歌名与歌手共存在 {dup_cnt} 份文件",
        })

    origin_info = (origin_cache or {}).get(track["guid"]) or {}
    oct_val = int(origin_info.get("origin_cover_type") or 0)  # 1=官方原唱, 2=官方翻唱/舞台版, 0=未知
    orig_song = str(origin_info.get("original_song") or "")
    orig_artists = [str(x) for x in (origin_info.get("original_artists") or []) if x]

    hard_codes = {"rerecord", "karaoke", "remix", "duplicate"}
    has_hard = bool(codes & hard_codes)
    has_live = "live" in codes
    has_remaster = "remaster" in codes

    # Build authoritative origin summary when available
    origin_summary = ""
    if oct_val == 2:
        if orig_artists:
            origin_summary = f"官方标注翻唱/舞台版 · 原唱：{' / '.join(orig_artists)}《{orig_song or track.get('title', '')}》"
        else:
            origin_summary = "官方标注翻唱 / 舞台衍生版"
    elif oct_val == 1:
        origin_summary = "网易云官方认证原唱 / 原曲"

    manual = marks.get(track["guid"], "auto")
    if manual == "verified":
        status = "verified_manual"
        tier = "verified_manual"
    elif manual == "ignored":
        status = "ignored_manual"
        tier = "ignored_manual"
    elif manual == "flagged":
        status = "flagged_manual"
        tier = "non_original"
        if not reasons:
            reasons.append({
                "code": "manual",
                "label": "手动标记待替换",
                "detail": "由你手动勾选为非原版 / 待寻找替换",
            })
    elif has_hard:
        status = "flagged_auto"
        tier = "non_original"
    elif oct_val == 1:
        # Official original recording (even if it's an original Live song or compilation/remaster)
        status = "original_official"
        tier = "original_official"
    elif has_live or oct_val == 2:
        # Live / stage cover: separate optional tier (NOT treated as broken non-original)
        status = "live_cover"
        tier = "live_cover"
        if oct_val == 2 and origin_summary:
            reasons.insert(0, {
                "code": "official_cover",
                "label": "官方原唱核验",
                "detail": origin_summary,
            })
    elif has_remaster:
        status = "flagged_auto"
        tier = "non_original"
    else:
        status = "clean"
        tier = "clean"

    return {
        "status": status,
        "tier": tier,
        "manual_mark": manual,
        "is_flagged": tier == "non_original",
        "is_live_cover": tier == "live_cover",
        "reasons": reasons,
        "duplicate_count": dup_cnt,
        "origin_cover_type": oct_val,
        "original_song": orig_song,
        "original_artists": orig_artists,
        "origin_summary": origin_summary,
    }


class MusicIndexCache:
    """Lightweight stale-while-revalidate read-only index of trim.music DB."""

    def __init__(self, db_path: str = MUSIC_DB_PATH):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._refresh_thread: threading.Thread | None = None
        self._last_check = 0.0
        self._last_rebuild = 0.0
        self._fingerprint: tuple | None = None
        self._data: dict[str, Any] = {
            "tracks_by_guid": {},
            "tracks_by_path": {},
            "libraries": [],
            "tracks_list": [],
            "dup_counts": {},
        }

    def _compute_fingerprint(self) -> tuple:
        conn = _open_ro(self.db_path)
        try:
            cur = conn.cursor()
            t = cur.execute(
                "SELECT count(*), coalesce(max(id),0), coalesce(max(updated_at),''), "
                "coalesce(sum(CASE WHEN coalesce(is_audio_file_deleted,0)=0 AND coalesce(is_admin_deleted,0)=0 THEN 1 ELSE 0 END),0) "
                "FROM track"
            ).fetchone()
            a = cur.execute(
                "SELECT count(*), coalesce(max(id),0), coalesce(max(updated_at),''), coalesce(sum(size),0), "
                "coalesce(sum(CASE WHEN coalesce(is_physical_file_deleted,0)=0 THEN 1 ELSE 0 END),0) "
                "FROM audio_file"
            ).fetchone()
            al = cur.execute(
                "SELECT count(*), coalesce(max(id),0), coalesce(max(updated_at),'') FROM album"
            ).fetchone()
            l = cur.execute(
                "SELECT count(*), coalesce(max(id),0), coalesce(max(updated_at),'') FROM lyric"
            ).fetchone()
            s = cur.execute(
                "SELECT count(*), coalesce(max(id),0), coalesce(max(updated_at),''), coalesce(max(content_last_changed_at),'') "
                "FROM shared_library"
            ).fetchone()
            f = cur.execute(
                "SELECT count(*), coalesce(max(id),0), coalesce(max(updated_at),'') FROM favorite_track"
            ).fetchone()
            return (tuple(t), tuple(a), tuple(al), tuple(l), tuple(s), tuple(f))
        finally:
            conn.close()

    def _build(self) -> dict[str, Any]:
        conn = _open_ro(self.db_path)
        try:
            cur = conn.cursor()
            libs = [
                dict(r)
                for r in cur.execute(
                    "SELECT id, guid, path, metadata_preference, auto_download_lyric FROM shared_library"
                ).fetchall()
            ]
            artists_by_track: dict[int, list[str]] = {}
            artist_objs_by_track: dict[int, list[dict[str, str]]] = {}
            artists_by_name: dict[str, dict[str, str]] = {}
            for r in cur.execute(
                """
                SELECT ta.track_id, ar.name, ar.guid AS artist_guid
                FROM track_artist ta
                JOIN artist ar ON ar.id = ta.artist_id
                ORDER BY ta.track_id, ta.artist_order
                """
            ).fetchall():
                aname = r["name"] or ""
                aguid = r["artist_guid"] or ""
                artists_by_track.setdefault(r["track_id"], []).append(aname)
                if aname:
                    artist_objs_by_track.setdefault(r["track_id"], []).append({"guid": aguid, "name": aname})
                    if aguid:
                        artists_by_name.setdefault(aname.strip().casefold(), {"guid": aguid, "name": aname})

            lyrics_by_track: dict[int, list[dict]] = {}
            for r in cur.execute(
                "SELECT id, track_id, source, path FROM lyric"
            ).fetchall():
                lyrics_by_track.setdefault(r["track_id"], []).append(
                    {"id": r["id"], "source": r["source"], "path": r["path"]}
                )

            fav_ids: set[int] = set()
            fav_by_user: dict[str, set[int]] = {}
            for r in cur.execute("SELECT user_id, track_id FROM favorite_track").fetchall():
                tid_int = r[1]
                uid_str = str(r[0] or "")
                fav_ids.add(tid_int)
                if uid_str:
                    fav_by_user.setdefault(uid_str, set()).add(tid_int)

            rows = cur.execute(
                """
                SELECT
                    t.id, t.guid, t.title, t.cover_guid, t.year, t.disc_no, t.track_no,
                    t.duration_ms, t.shared_library_id, t.is_audio_file_deleted, t.is_admin_deleted,
                    af.path AS file_path, af.name AS file_name, af.suffix, af.size,
                    af.bitrate, af.sample_rate, af.bit_depth, af.channel, af.codec,
                    af.is_physical_file_deleted,
                    al.guid AS album_guid, al.name AS album_name, al.cover_guid AS album_cover_guid, al.release_date AS album_date
                FROM track t
                JOIN audio_file af ON af.id = t.audio_file_id
                LEFT JOIN album al ON al.id = t.album_id
                WHERE coalesce(t.is_audio_file_deleted, 0) = 0
                  AND coalesce(t.is_admin_deleted, 0) = 0
                  AND coalesce(af.is_physical_file_deleted, 0) = 0
                ORDER BY t.id DESC
                """
            ).fetchall()

            by_guid: dict[str, dict[str, Any]] = {}
            by_path: dict[str, dict[str, Any]] = {}
            tracks_list: list[dict[str, Any]] = []
            dup_counts: dict[str, int] = {}
            albums_by_key: dict[tuple[str, str], dict[str, str]] = {}

            for r in rows:
                tid = r["id"]
                guid = r["guid"]
                fpath = r["file_path"] or ""
                if fpath and not os.path.exists(fpath):
                    continue
                artists = artists_by_track.get(tid, [])
                lrc_list = lyrics_by_track.get(tid, [])
                cover = r["cover_guid"] or r["album_cover_guid"] or ""
                sr = r["sample_rate"] or 0
                bd = r["bit_depth"] or 0
                suffix = (r["suffix"] or "").lower()
                is_lossless = suffix in ("flac", "wav", "alac", "ape", "dsf", "dff", "aiff")
                is_hires = is_lossless and (bd >= 24 or sr > 48000)

                item = {
                    "id": tid,
                    "guid": guid,
                    "title": r["title"] or r["file_name"] or "",
                    "artists": artists,
                    "artist_objs": artist_objs_by_track.get(tid, []),
                    "artist_str": " / ".join(artists),
                    "album": r["album_name"] or "",
                    "album_guid": r["album_guid"] or "",
                    "year": r["year"] or (r["album_date"] or "")[:4],
                    "release_date": r["album_date"] or "",
                    "duration_ms": r["duration_ms"] or 0,
                    "path": fpath,
                    "file_name": r["file_name"] or "",
                    "suffix": suffix,
                    "size": r["size"] or 0,
                    "bitrate": r["bitrate"] or 0,
                    "sample_rate": sr,
                    "bit_depth": bd,
                    "channel": r["channel"] or 2,
                    "codec": r["codec"] or suffix,
                    "is_lossless": is_lossless,
                    "is_hires": is_hires,
                    "has_cover": bool(cover),
                    "cover_guid": cover,
                    "has_lyric": len(lrc_list) > 0,
                    "lyric_count": len(lrc_list),
                    "is_favorite": tid in fav_ids,
                    "shared_library_id": r["shared_library_id"],
                }
                skey = normalize_song_key(item["title"], item["artist_str"])
                dup_counts[skey] = dup_counts.get(skey, 0) + 1
                by_guid[guid] = item
                if fpath:
                    by_path[os.path.realpath(fpath)] = item
                    by_path[fpath] = item
                if item["album_guid"] and item["album"]:
                    al_cf = item["album"].strip().casefold()
                    ar_cf = (artists[0] if artists else "").strip().casefold()
                    albums_by_key.setdefault((al_cf, ar_cf), {"guid": item["album_guid"], "name": item["album"]})
                    albums_by_key.setdefault((al_cf, ""), {"guid": item["album_guid"], "name": item["album"]})
                tracks_list.append(item)

            return {
                "tracks_by_guid": by_guid,
                "tracks_by_path": by_path,
                "libraries": libs,
                "tracks_list": tracks_list,
                "dup_counts": dup_counts,
                "artists_by_name": artists_by_name,
                "albums_by_key": albums_by_key,
                "fav_by_user": fav_by_user,
            }
        finally:
            conn.close()

    def _trigger_bg_refresh(self, fp: tuple) -> None:
        with self._lock:
            if self._refresh_thread and self._refresh_thread.is_alive():
                return
            now = time.monotonic()
            if now - self._last_rebuild < 5.0:
                return
            self._last_rebuild = now

            def _worker() -> None:
                try:
                    data = self._build()
                    with self._lock:
                        self._data = data
                        self._fingerprint = fp
                except Exception as exc:
                    log.warning("Music index refresh failed: %s", exc)

            t = threading.Thread(target=_worker, daemon=True)
            self._refresh_thread = t
            t.start()

    def get(self, force: bool = False) -> dict[str, Any]:
        if force or self._fingerprint is None:
            try:
                fp = self._compute_fingerprint()
                data = self._build()
                with self._lock:
                    self._data = data
                    self._fingerprint = fp
                    self._last_check = time.monotonic()
                    self._last_rebuild = self._last_check
            except Exception as exc:
                log.warning("Initial music index build failed: %s", exc)
            return self._data

        now = time.monotonic()
        if now - self._last_check >= 3.0:
            self._last_check = now
            try:
                fp = self._compute_fingerprint()
                if fp != self._fingerprint:
                    self._trigger_bg_refresh(fp)
            except Exception as exc:
                log.debug("Fingerprint check failed: %s", exc)
        return self._data

    def get_track_by_guid(self, guid: str) -> dict[str, Any] | None:
        return self.get()["tracks_by_guid"].get(guid)

    def get_track_by_path(self, path: str) -> dict[str, Any] | None:
        d = self.get()["tracks_by_path"]
        return d.get(path) or d.get(os.path.realpath(path))

    def get_libraries(self) -> list[dict[str, Any]]:
        return list(self.get()["libraries"])

    def get_discover_data(self) -> dict[str, Any]:
        """Return personalized favorites, recent albums, top artists, and style tags."""
        data = self.get()
        tracks_by_id = {t["id"]: t for t in data["tracks_list"]}

        conn = _open_ro(self.db_path)
        try:
            cur = conn.cursor()
            # Favorites + top played fallback
            fav_rows = cur.execute(
                """
                SELECT track_id FROM favorite_track ORDER BY id DESC LIMIT 16
                """
            ).fetchall()
            fav_tracks = [tracks_by_id[r[0]] for r in fav_rows if r[0] in tracks_by_id]

            recent_play_rows = cur.execute(
                """
                SELECT track_id, play_count FROM play_history ORDER BY updated_at DESC LIMIT 12
                """
            ).fetchall()
            recent_tracks = [
                {**_brief(tracks_by_id[r[0]]), "play_count": r[1]}
                for r in recent_play_rows
                if r[0] in tracks_by_id
            ]

            album_rows = cur.execute(
                """
                SELECT al.id, al.guid, al.name, al.cover_guid, al.release_date,
                       GROUP_CONCAT(DISTINCT ar.name) AS artists,
                       COUNT(DISTINCT t.id) AS track_count
                FROM album al
                JOIN track t ON t.album_id = al.id AND coalesce(t.is_audio_file_deleted,0)=0
                JOIN audio_file af ON af.id = t.audio_file_id AND coalesce(af.is_physical_file_deleted,0)=0
                LEFT JOIN album_artist aa ON aa.album_id = al.id
                LEFT JOIN artist ar ON ar.id = aa.artist_id
                GROUP BY al.id
                ORDER BY al.id DESC
                LIMIT 12
                """
            ).fetchall()
            recent_albums = [
                {
                    "id": r["id"],
                    "guid": r["guid"],
                    "name": r["name"],
                    "cover_guid": r["cover_guid"] or "",
                    "release_date": r["release_date"] or "",
                    "artist": r["artists"] or "",
                    "track_count": r["track_count"],
                }
                for r in album_rows
            ]

            artist_rows = cur.execute(
                """
                SELECT ar.id, ar.name,
                       COALESCE(NULLIF(ar.cover_guid, ''), MAX(NULLIF(al.cover_guid, '')), MAX(NULLIF(t.cover_guid, ''))) AS cover_guid,
                       CASE WHEN ar.cover_guid IS NOT NULL AND ar.cover_guid != '' THEN 'artist' ELSE 'album' END AS cover_type,
                       COUNT(DISTINCT ta.track_id) AS track_count
                FROM artist ar
                JOIN track_artist ta ON ta.artist_id = ar.id
                JOIN track t ON t.id = ta.track_id AND coalesce(t.is_audio_file_deleted,0)=0
                LEFT JOIN album al ON al.id = t.album_id
                GROUP BY ar.id
                ORDER BY track_count DESC, ar.id DESC
                LIMIT 14
                """
            ).fetchall()
            top_artists = [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "cover_guid": r["cover_guid"] or "",
                    "cover_type": r["cover_type"] or "artist",
                    "track_count": r["track_count"],
                }
                for r in artist_rows
            ]
        finally:
            conn.close()

        # Infer style/discover quick tags tailored to the user's actual collection
        styles = [
            {"label": "华语流行精选", "query": "邓紫棋 林俊杰 周杰伦 单依纯"},
            {"label": "Taylor Swift 经典原版", "query": "Taylor Swift Speak Now"},
            {"label": "日系燃曲 / ACG", "query": "LiSA 泽野弘之 milet"},
            {"label": "华语经典女声", "query": "A-Lin 田馥甄 徐佳莹 张靓颖"},
            {"label": "影视动漫原声", "query": "凡人修仙传 原声"},
            {"label": "24bit Hi-Res 无损", "query": "无损 Hi-Res 热门"},
        ]

        return {
            "favorites": [_brief(t) for t in fav_tracks],
            "recent_played": recent_tracks,
            "recent_albums": recent_albums,
            "top_artists": top_artists,
            "styles": styles,
        }

    def audit_library(self) -> dict[str, Any]:
        data = self.get()
        tracks = data["tracks_list"]
        dup_counts = data.get("dup_counts", {})
        marks = load_version_marks()
        origin_cache = load_origin_cache()

        hires = []
        lossless = []
        lossy = []
        missing_cover = []
        missing_lyric = []
        version_warnings = []
        live_covers = []
        verified_overrides = []
        ignored_overrides = []
        enriched_tracks = []

        for t in tracks:
            va = analyze_track_version(t, dup_counts, marks, origin_cache)
            brief = {**_brief(t), "version": va}
            enriched_tracks.append(brief)

            if t["is_hires"]:
                hires.append(brief)
            elif t["is_lossless"]:
                lossless.append(brief)
            else:
                lossy.append(brief)

            if not t["has_cover"]:
                missing_cover.append(brief)
            if not t["has_lyric"]:
                missing_lyric.append(brief)

            if va["is_flagged"]:
                version_warnings.append(brief)
            elif va["is_live_cover"]:
                live_covers.append(brief)
            elif va["status"] == "verified_manual":
                verified_overrides.append(brief)
            elif va["status"] == "ignored_manual":
                ignored_overrides.append(brief)

        return {
            "total": len(tracks),
            "hires_count": len(hires),
            "lossless_count": len(lossless),
            "lossy_count": len(lossy),
            "missing_cover_count": len(missing_cover),
            "missing_lyric_count": len(missing_lyric),
            "version_warning_count": len(version_warnings),
            "live_cover_count": len(live_covers),
            "verified_override_count": len(verified_overrides),
            "ignored_override_count": len(ignored_overrides),
            "libraries": data["libraries"],
            "issues": {
                "lossy": lossy[:100],
                "missing_cover": missing_cover[:100],
                "missing_lyric": missing_lyric[:100],
                "version_warnings": version_warnings[:100],
                "live_covers": live_covers[:100],
                "verified_overrides": verified_overrides[:100],
                "ignored_overrides": ignored_overrides[:100],
            },
            "tracks": enriched_tracks,
        }


def _brief(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": t["id"],
        "guid": t["guid"],
        "title": t["title"],
        "artist": t["artist_str"],
        "album": t["album"],
        "year": t.get("year", ""),
        "release_date": t.get("release_date", ""),
        "cover_guid": t.get("cover_guid", ""),
        "path": t["path"],
        "file_name": t["file_name"],
        "suffix": t["suffix"],
        "sample_rate": t["sample_rate"],
        "bit_depth": t["bit_depth"],
        "bitrate": t["bitrate"],
        "is_lossless": t["is_lossless"],
        "is_hires": t["is_hires"],
        "has_cover": t["has_cover"],
        "has_lyric": t["has_lyric"],
        "is_favorite": t.get("is_favorite", False),
        "duration_ms": t["duration_ms"],
    }


def list_music_dirs(roots: list[str] | None = None) -> dict[str, Any]:
    """List library roots and subdirectories up to depth 3 for download directory selection."""
    if not roots:
        roots = [os.environ["FNOS_MUSIC_ROOT"]]
    result_roots = []
    for root in roots:
        root_real = os.path.realpath(root)
        dirs = []
        if os.path.isdir(root):
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(
                    d for d in dirnames if not d.startswith(".") and not d.startswith("@")
                )
                rel = os.path.relpath(dirpath, root)
                depth = 0 if rel == "." else rel.count(os.sep) + 1
                if depth > 3:
                    dirnames[:] = []
                    continue
                audio_cnt = sum(
                    1
                    for fn in filenames
                    if os.path.splitext(fn)[1].lower()
                    in (".flac", ".mp3", ".m4a", ".wav", ".aac", ".ogg", ".opus", ".ape", ".alac")
                )
                dirs.append(
                    {
                        "path": dirpath,
                        "rel": "" if rel == "." else rel,
                        "name": os.path.basename(dirpath) if rel != "." else os.path.basename(root) + " (根目录)",
                        "depth": depth,
                        "audio_count": audio_cnt,
                    }
                )
        result_roots.append({"root": root, "real_root": root_real, "dirs": dirs})
    return {"roots": result_roots}
