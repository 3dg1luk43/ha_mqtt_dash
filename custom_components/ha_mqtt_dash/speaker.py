"""Per-panel speaker: announcements (text-to-speech) and short sounds.

Home Assistant gets the audio itself (a TTS message straight from the TTS
engine, a media-library item or a URL) and serves it to the panel as plain HTTP
from the video server (port 8765, ``/audio/<id>.<ext>``): the panel can't reach
Home Assistant's own port, and iOS 5 can't fetch most HTTPS. A format the iPad
can't play (Ogg, FLAC, …) is converted to MP3 with ffmpeg; TTS is MP3 already.

The request goes through the panel outbox (delivery.py), so a sleeping panel is
woken and the request re-sent until the panel has it. The panel plays clips in
order, pauses a playing video meanwhile, and reports
``{"id", "state": playing | ended | stopped | error}`` on ``mqttdash/dev/<id>/audio``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import shutil
import time
from typing import Any, Dict, Optional, Tuple

_LOGGER = logging.getLogger(__name__)

SIGNAL_AUDIO_UPDATED = "ha_mqtt_dash_audio_updated"
MAX_BYTES = 8 * 1024 * 1024   # an announcement or a sound, not an album (held in memory)
KEEP_S = 600                  # a clip is served (and counted as playing / waiting) this long at most
PLAY_TIMEOUT = 60             # the panel has the request but doesn't say it plays: give up
CONVERT_TIMEOUT = 60          # ffmpeg converting a clip

# What the iPad plays (AVAudioPlayer, iOS 5): extension -> content type
PLAYABLE = {"mp3": "audio/mpeg", "aac": "audio/aac", "m4a": "audio/mp4", "wav": "audio/wav",
            "aiff": "audio/aiff", "caf": "audio/x-caf"}


def sniff(data: bytes) -> Optional[str]:
    """The audio format from the file's first bytes (extensions and content types lie)."""
    head = data[:12]
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF:
        if head[1] & 0xF6 == 0xF0:
            return "aac"          # ADTS (layer bits 00)
        if head[1] & 0xE0 == 0xE0:
            return "mp3"          # MPEG audio frame
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head[:4] == b"caff":
        return "caf"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    return None


def tts_message(media_id: str) -> Optional[str]:
    """The text of a TTS media-source id (media-source://tts/<engine>?message=…)."""
    if not media_id.startswith("media-source://tts/"):
        return None
    from yarl import URL
    msg = URL(media_id).query.get("message")
    return msg.strip() if msg and msg.strip() else None


def clip_title(media_id: str, title: Optional[str] = None) -> str:
    text = title or tts_message(media_id) or media_id.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "Sound"
    return text if len(text) <= 80 else text[:79] + "…"


def capped(data):
    """The clip, if the panel can take it (it's held in memory on both sides)."""
    if len(data) > MAX_BYTES:
        raise ValueError(f"too long for the panel's speaker (more than {MAX_BYTES // 1048576} MB)")
    if not data:
        raise ValueError("no audio")
    return data


async def to_mp3(data: bytes, ffmpeg: Optional[str] = None) -> bytes:
    """Convert audio the iPad can't play: mono 64 kbit/s (the iPad has one
    speaker), at most KEEP_S long, all in memory."""
    proc = await asyncio.create_subprocess_exec(
        ffmpeg or shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
        "-vn", "-t", str(KEEP_S), "-ac", "1", "-b:a", "64k", "-f", "mp3", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), CONVERT_TIMEOUT)
    except BaseException as exc:   # timed out or cancelled: don't leave ffmpeg behind
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            raise ValueError("converting the audio for the panel took too long") from None
        raise
    if proc.returncode != 0 or not out:
        raise ValueError(f"couldn't convert the audio for the panel: {err.decode(errors='replace').strip()[:200]}")
    return capped(out)


class PanelAudio:
    """Owner of the panels' clips: fetch, serve, send, follow what the panel reports."""

    def __init__(self, hass, bridge) -> None:
        self.hass, self.bridge = hass, bridge
        self.clips: Dict[str, Dict[str, Dict[str, Any]]] = {}   # device_id -> clip id -> clip
        self.error: Dict[str, str] = {}                          # device_id -> last error
        self._unsub = None
        self._timers: set = set()

    async def async_setup(self) -> None:
        from homeassistant.components import mqtt  # type: ignore
        from .const import FIXED_DEVICE_BASE
        self._unsub = await mqtt.async_subscribe(self.hass, f"{FIXED_DEVICE_BASE}/+/audio", self._on_panel_event)

    async def async_unload(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        for handle in self._timers:
            handle.cancel()
        self._timers.clear()
        server = getattr(self.bridge.video, "server", None)
        if server:
            server.mounts.pop("audio", None)
        self.clips.clear()

    # ── state for the entity ──

    def state(self, device_id: str) -> Dict[str, Any]:
        clips = list((self.clips.get(device_id) or {}).values())
        playing = [c for c in clips if c["state"] == "playing"]
        waiting = [c for c in clips if c["state"] == "loading"]
        cur = (playing or waiting or [None])[0]
        return {"state": "playing" if playing else "loading" if waiting else None,
                "title": cur["title"] if cur else None, "queued": len(waiting) if playing else max(0, len(waiting) - 1),
                "error": self.error.get(device_id)}

    def _changed(self, device_id: str) -> None:
        from homeassistant.helpers.dispatcher import async_dispatcher_send  # type: ignore
        async_dispatcher_send(self.hass, SIGNAL_AUDIO_UPDATED, device_id)

    # ── playing ──

    async def async_play(self, device_id: str, media_id: str, *, entity_id: Optional[str] = None,
                         title: Optional[str] = None) -> Optional[str]:
        """Fetch the audio, then send it to the panel; returns the clip id (None:
        stopped, or the integration unloaded, while the audio was fetched)."""
        self._prune()
        # Listed (buffering) from the start, so a Stop meanwhile cancels it
        clip_id = secrets.token_urlsafe(9)
        clip = {"id": clip_id, "title": clip_title(media_id, title), "state": "loading", "data": None,
                "ext": None, "created": time.monotonic()}
        self.clips.setdefault(device_id, {})[clip_id] = clip
        self.error.pop(device_id, None)
        self._later(KEEP_S, self._expire, device_id, clip_id)
        self._changed(device_id)
        try:
            data, ext = await self._fetch(media_id, entity_id)
            fmt = sniff(data) or (ext or "").lower().lstrip(".") or None
            if fmt not in PLAYABLE:
                data, fmt = await to_mp3(data, self._ffmpeg()), "mp3"
        except BaseException as err:
            if (self.clips.get(device_id) or {}).pop(clip_id, None) is not None and not isinstance(err, asyncio.CancelledError):
                self.error[device_id] = str(err) or type(err).__name__
            self._changed(device_id)
            raise
        if clip_id not in (self.clips.get(device_id) or {}):
            return None   # stopped (or unloaded) meanwhile
        clip["data"], clip["ext"] = data, fmt
        server = await self.bridge.video._ensure_server()
        server.mounts["audio"] = self._serve
        url = f"http://{await self.bridge.video._source_ip()}:{self.bridge.video.port}/audio/{clip_id}.{fmt}"
        await self.bridge.async_send_device_request(device_id, "play_audio", {"url": url, "id": clip_id, "title": clip["title"]})
        from .delivery import TTL
        self._later(TTL["play_audio"] + PLAY_TIMEOUT, self._check_started, device_id, clip_id)
        return clip_id

    def _later(self, delay: float, fn, *args) -> None:
        """call_later that async_unload cancels."""
        def fire() -> None:
            self._timers.discard(handle)
            fn(*args)
        handle = self.hass.loop.call_later(delay, fire)
        self._timers.add(handle)

    def _expire(self, device_id: str, clip_id: str) -> None:
        """Whatever the panel did or didn't report (a lost "ended"): the clip is over."""
        if (self.clips.get(device_id) or {}).pop(clip_id, None) is not None:
            self._changed(device_id)

    async def async_stop(self, device_id: str) -> None:
        had = self.clips.pop(device_id, None)
        await self.bridge.async_send_device_request(device_id, "stop_audio")
        if had:
            self._changed(device_id)

    def note_undelivered(self, device_id: str, clip_id: Optional[str]) -> None:
        """The panel never acknowledged the request (asleep, off, out of reach)."""
        self._fail(device_id, clip_id, "The panel didn't respond")

    def _check_started(self, device_id: str, clip_id: str) -> None:
        mine = self.clips.get(device_id) or {}
        clip = mine.get(clip_id)
        if not clip or clip["state"] != "loading":
            return
        if any(c["state"] == "playing" for c in mine.values()):   # queued behind a long one: wait
            self._later(PLAY_TIMEOUT, self._check_started, device_id, clip_id)
            return
        # Acknowledged, never played (an app without a speaker?)
        self._fail(device_id, clip_id, "The panel didn't play it (does its app support announcements?)")

    def _fail(self, device_id: str, clip_id: Optional[str], error: str) -> None:
        clip = (self.clips.get(device_id) or {}).pop(clip_id or "", None)
        if clip is None:
            return
        _LOGGER.warning("speaker on %s: %s", device_id, error)   # not the title: it's the spoken text
        self.error[device_id] = error
        self._changed(device_id)

    def _prune(self) -> None:
        now = time.monotonic()
        for device_id, mine in list(self.clips.items()):
            for cid in [c for c, clip in mine.items() if now - clip["created"] > KEEP_S]:
                mine.pop(cid)
            if not mine:
                self.clips.pop(device_id)

    # ── fetching ──

    def _ffmpeg(self) -> Optional[str]:
        return shutil.which("ffmpeg")   # like the video relay (HA's images ship it)

    async def _fetch(self, media_id: str, entity_id: Optional[str]) -> Tuple[bytes, Optional[str]]:
        from homeassistant.components import media_source  # type: ignore
        if media_source.is_media_source_id(media_id):
            if media_id.startswith("media-source://tts/"):
                # Straight from the TTS engine (MP3 unless the call asks otherwise): no HTTP
                from homeassistant.components import tts  # type: ignore
                ext, data = await tts.async_get_media_source_audio(self.hass, media_id)
                return capped(data), ext
            play = await media_source.async_resolve_media(self.hass, media_id, entity_id)
            path = getattr(play, "path", None)
            if path:
                data = await self.hass.async_add_executor_job(_read_capped, str(path))
                return data, str(path).rsplit(".", 1)[-1]
            media_id = play.url
        from homeassistant.components.media_player.browse_media import async_process_play_media_url  # type: ignore
        from homeassistant.helpers.aiohttp_client import async_get_clientsession  # type: ignore
        import aiohttp
        url = async_process_play_media_url(self.hass, media_id)
        data = bytearray()
        async with async_get_clientsession(self.hass).get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
            r.raise_for_status()
            async for chunk in r.content.iter_chunked(65536):
                data += chunk
                if len(data) > MAX_BYTES:
                    capped(data)
        name = url.split("?")[0].rsplit("/", 1)[-1]
        return capped(bytes(data)), (name.rsplit(".", 1)[-1] if "." in name else None)

    # ── serving and the panel's reports ──

    async def _serve(self, request):
        from aiohttp import web
        clip_id = request.match_info["path"].split(".", 1)[0]
        clip = next((m[clip_id] for m in self.clips.values() if clip_id in m), None)
        if not clip or clip["data"] is None:
            raise web.HTTPNotFound()
        return web.Response(body=clip["data"], content_type=PLAYABLE[clip["ext"]], headers={"Cache-Control": "no-store"})

    async def _on_panel_event(self, msg) -> None:
        parts = (getattr(msg, "topic", "") or "").split("/")
        if len(parts) < 4:
            return
        device_id = parts[2]
        try:
            ev = json.loads(msg.payload if isinstance(msg.payload, str) else msg.payload.decode())
        except Exception:
            return
        if not isinstance(ev, dict):
            return
        mine = self.clips.get(device_id) or {}
        clip = mine.get(str(ev.get("id")))
        if clip is None:
            return
        state = ev.get("state")
        if state == "playing":
            clip["state"] = "playing"
        elif state == "error":
            self._fail(device_id, clip["id"], f"The panel couldn't play it: {ev.get('error') or 'unknown error'}")
            return
        elif state in ("ended", "stopped"):
            mine.pop(clip["id"], None)
        else:
            return
        self._changed(device_id)


def _read_capped(path: str) -> bytes:
    with open(path, "rb") as f:
        data = f.read(MAX_BYTES + 1)
    return capped(data)
