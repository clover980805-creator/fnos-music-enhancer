"""Async & sync client for OwnTone HTTP JSON API (AirPlay 2 multi-room engine)."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlencode

import httpx

log = logging.getLogger("owntone_client")

OWNTONE_URL = "http://127.0.0.1:3689"


class OwnToneClient:
    """Wrapper around OwnTone REST API for multi-room AirPlay control."""

    def __init__(self, base_url: str = OWNTONE_URL):
        self.base_url = base_url.rstrip("/")
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(10.0, connect=2.0),
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def get_outputs(self) -> list[dict[str, Any]]:
        r = await self.client.get("/api/outputs")
        r.raise_for_status()
        return r.json().get("outputs", [])

    async def set_output(
        self,
        output_id: str,
        selected: bool | None = None,
        volume: int | None = None,
        offset_ms: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if selected is not None:
            payload["selected"] = bool(selected)
        if volume is not None:
            payload["volume"] = max(0, min(100, int(volume)))
        if offset_ms is not None:
            payload["offset_ms"] = int(offset_ms)
        r = await self.client.put(f"/api/outputs/{output_id}", json=payload)
        r.raise_for_status()
        return r.json() if r.content else {"ok": True}

    async def set_selected_outputs(self, output_ids: list[str]) -> dict[str, Any]:
        r = await self.client.put("/api/outputs/set", json={"outputs": output_ids}, timeout=20.0)
        r.raise_for_status()
        return r.json() if r.content else {"ok": True}

    async def get_player(self) -> dict[str, Any]:
        r = await self.client.get("/api/player")
        r.raise_for_status()
        return r.json()

    async def get_queue(self) -> dict[str, Any]:
        r = await self.client.get("/api/queue")
        r.raise_for_status()
        return r.json()

    async def player_cmd(self, cmd: str, params: dict[str, Any] | None = None) -> None:
        q = f"?{urlencode(params)}" if params else ""
        r = await self.client.put(f"/api/player/{cmd}{q}")
        if r.status_code == 500 and cmd in ("pause", "stop"):
            state = (await self.get_player()).get("state")
            if state == "stop" or (cmd == "pause" and state == "pause"):
                return
        r.raise_for_status()

    async def release_to_local(self) -> None:
        """Stop OwnTone playback, clear queue, and deselect all outputs cleanly."""
        await self.player_cmd("stop")
        await self.set_selected_outputs([])
        response = await self.client.put("/api/queue/clear")
        response.raise_for_status()

    async def find_track_uri_by_path(self, file_path: str, title: str = "") -> str | None:
        """Locate OwnTone library:track:<id> matching the file path on NAS."""
        import os
        import re

        basename = os.path.basename(file_path)
        escaped_path = file_path.replace("\\", "\\\\").replace('"', '\\"')
        try:
            r = await self.client.get(
                "/api/search",
                params={"type": "tracks", "expression": f'path is "{escaped_path}"', "limit": 5},
            )
            if r.status_code == 200:
                items = r.json().get("tracks", {}).get("items", [])
                for it in items:
                    if it.get("path") == file_path or os.path.basename(it.get("path", "")) == basename:
                        return it.get("uri")
        except Exception as exc:
            log.debug("OwnTone exact path search failed for %s: %s", file_path, exc)

        stem = os.path.splitext(basename)[0]
        clean_title = re.sub(r"\s*[\(（\[【][^\)）\]】]*[\)）\]】]", "", title or "").strip()
        clean_title = re.sub(r"\s*[-–—]\s*Live\b.*$", "", clean_title, flags=re.IGNORECASE).strip()
        stem_song = stem.split(" - ", 1)[1].strip() if " - " in stem else ""

        queries: list[str] = []
        for q in (title, clean_title, stem_song, stem):
            if q and q not in queries:
                queries.append(q)

        for q in queries:
            try:
                r = await self.client.get(
                    "/api/search",
                    params={"type": "tracks", "query": q, "limit": 25},
                )
                if r.status_code != 200:
                    continue
                items = r.json().get("tracks", {}).get("items", [])
                for it in items:
                    if it.get("path") == file_path or os.path.basename(it.get("path", "")) == basename:
                        return it.get("uri")
            except Exception as exc:
                log.debug("OwnTone search failed for %s: %s", q, exc)
        return None

    async def play_uris(self, uris: list[str], clear: bool = True, position_ms: int = 0) -> dict[str, Any]:
        import asyncio

        if not uris:
            raise ValueError("uris must not be empty")
        params: dict[str, Any] = {
            "uris": ",".join(uris),
            "clear": "true" if clear else "false",
            "playback": "start",
        }
        r = await self.client.post("/api/queue/items/add", params=params, timeout=20.0)
        if r.status_code >= 500:
            # Recover from transient RTSP teardown / state transition in OwnTone
            await self.player_cmd("stop")
            await asyncio.sleep(0.22)
            r = await self.client.post("/api/queue/items/add", params={"uris": ",".join(uris), "clear": "true"})
            r.raise_for_status()
            await self.player_cmd("play")
        else:
            r.raise_for_status()
        if position_ms > 500:
            try:
                await self.player_cmd("seek", {"position_ms": int(position_ms)})
            except Exception:
                pass
        return r.json() if r.content else {"ok": True}

    async def trigger_rescan(self) -> bool:
        try:
            response = await self.client.put("/api/update")
            response.raise_for_status()
            return True
        except Exception as exc:
            log.warning("OwnTone update trigger failed: %s", exc)
            return False
