"""Request signature helper matching fnOS trim.music authx format."""

import os
import hashlib
import random
import re
import time
from urllib.parse import parse_qsl, unquote, urlencode

AUTHX_PREFIX = os.environ["FNOS_AUTHX_PREFIX"]
MUSIC_API_KEY = os.environ["FNOS_MUSIC_API_KEY"]


def _md5_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.md5(data).hexdigest()


def _serialize_sorted_params(params: dict) -> str:
    items: list[tuple[str, str]] = []
    for k in sorted(params.keys()):
        v = params[k]
        if v is None or isinstance(v, (dict, list)):
            continue
        items.append((str(k), str(v)))
    return urlencode(items).replace("+", "%20")


def _safe_decode_hash(raw: str) -> str:
    if not raw:
        return _md5_hex("")
    try:
        safe = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", raw)
        return _md5_hex(unquote(safe))
    except Exception:
        return _md5_hex(raw)


def build_authx(
    method: str,
    url_path_with_query: str,
    query_params: dict | None = None,
    body_bytes: bytes = b"",
    api_key: str = MUSIC_API_KEY,
) -> str:
    """Compute authx header value (nonce=...&timestamp=...&sign=...)."""
    m_upper = method.upper()
    if "?" in url_path_with_query:
        path_only, q_raw = url_path_with_query.split("?", 1)
        parsed = {
            k: v
            for k, v in parse_qsl(q_raw, keep_blank_values=True)
            if v not in ("undefined", "null")
        }
    else:
        path_only = url_path_with_query
        parsed = {}

    if m_upper == "GET":
        merged = {**(query_params or {}), **parsed}
        payload_hash = _safe_decode_hash(_serialize_sorted_params(merged))
    else:
        body_str = body_bytes.decode("utf-8") if body_bytes else ""
        payload_hash = _safe_decode_hash(body_str)

    nonce = f"{random.randint(100000, 999999):06d}"
    ts = str(int(time.time() * 1000))
    raw_sig = f"{AUTHX_PREFIX}_{path_only}_{nonce}_{ts}_{payload_hash}_{api_key}"
    sign = _md5_hex(raw_sig)
    return f"nonce={nonce}&timestamp={ts}&sign={sign}"
