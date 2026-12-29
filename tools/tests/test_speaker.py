import asyncio
import json
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.ha_mqtt_dash import speaker as sp
from custom_components.ha_mqtt_dash import video_relay as vr

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" * 50
TTS_ID = "media-source://tts/tts.piper?message=Dinner%20is%20ready&language=en&tts_options=%7B%7D"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_formats_are_told_by_their_bytes():
    assert sp.sniff(MP3) == "mp3" and sp.sniff(b"\xff\xfb\x90\x00") == "mp3"
    assert sp.sniff(b"\xff\xf1\x50\x80") == "aac"
    assert sp.sniff(b"RIFF\x24\x00\x00\x00WAVEfmt ") == "wav"
    assert sp.sniff(b"\x00\x00\x00\x20ftypM4A ") == "m4a"
    assert sp.sniff(b"FORM\x00\x00\x00\x00AIFF") == "aiff" and sp.sniff(b"caff\x00\x01") == "caf"
    assert sp.sniff(b"OggS\x00\x02") == "ogg" and sp.sniff(b"fLaC\x00") == "flac"
    assert sp.sniff(b"<html>") is None
    assert {"mp3", "aac", "m4a", "wav", "aiff", "caf"} == set(sp.PLAYABLE)


def test_titles():
    assert sp.tts_message(TTS_ID) == "Dinner is ready"
    assert sp.clip_title(TTS_ID) == "Dinner is ready"
    assert sp.clip_title("media-source://media_source/local/sounds/doorbell.mp3") == "doorbell.mp3"
    assert sp.clip_title("http://nas/a.mp3", "Doorbell") == "Doorbell"
    assert len(sp.clip_title("media-source://tts/x?message=" + "a" * 200)) == 80


class Harness:
    """PanelAudio with a real video server, a fake TTS engine and a recording bridge."""

    def __init__(self, monkeypatch, audio=("mp3", MP3)):
        import homeassistant.components.media_source as ms
        import homeassistant.components.tts as tts
        self.audio_out = audio
        self.tts_calls = []

        async def tts_audio(hass, media_id):
            self.tts_calls.append(media_id)
            return self.audio_out
        monkeypatch.setattr(tts, "async_get_media_source_audio", tts_audio, raising=False)
        monkeypatch.setattr(ms, "is_media_source_id", lambda m: m.startswith("media-source://"), raising=False)
        self.server = vr.MjpegServer(host="127.0.0.1", port=_free_port())
        self.sent = []

        async def ensure_server():
            return self.server

        async def source_ip():
            return "127.0.0.1"

        async def send(device_id, action, extra=None):
            self.sent.append((device_id, action, dict(extra or {})))
        self.bridge = SimpleNamespace(video=SimpleNamespace(port=self.server.port, server=self.server,
                                                            _ensure_server=ensure_server, _source_ip=source_ip),
                                      async_send_device_request=send)
        self.audio = sp.PanelAudio(MagicMock(), self.bridge)

    async def report(self, device_id, **ev):
        msg = SimpleNamespace(topic=f"mqttdash/dev/{device_id}/audio", payload=json.dumps(ev))
        await self.audio._on_panel_event(msg)


def test_tts_reaches_the_panel_and_follows_its_reports(monkeypatch):
    import aiohttp
    h = Harness(monkeypatch)

    async def run():
        await h.server.start()
        clip = await h.audio.async_play("kitchen", TTS_ID)
        assert h.tts_calls == [TTS_ID]                     # straight from the engine, no HTTP to HA
        ((did, action, extra),) = h.sent
        assert (did, action) == ("kitchen", "play_audio") and extra["id"] == clip and extra["title"] == "Dinner is ready"
        assert extra["url"] == f"http://127.0.0.1:{h.server.port}/audio/{clip}.mp3"
        assert h.audio.state("kitchen")["state"] == "loading"
        async with aiohttp.ClientSession() as http:
            async with http.get(extra["url"]) as r:
                assert r.status == 200 and r.headers["Content-Type"] == "audio/mpeg" and await r.read() == MP3
            second = await h.audio.async_play("kitchen", TTS_ID.replace("Dinner", "Pizza"))
            await h.report("kitchen", id=clip, state="playing")
            st = h.audio.state("kitchen")
            assert (st["state"], st["title"], st["queued"]) == ("playing", "Dinner is ready", 1)
            await h.report("kitchen", id="someone-else", state="ended")   # not ours: ignored
            await h.report("office", id=clip, state="ended")
            assert h.audio.state("kitchen")["state"] == "playing"
            await h.report("kitchen", id=clip, state="ended")
            assert h.audio.state("kitchen")["title"] == "Pizza is ready"
            async with http.get(extra["url"]) as r:
                assert r.status == 404                      # done: no longer served
            await h.report("kitchen", id=second, state="error", error="decode failed")
            st = h.audio.state("kitchen")
            assert st["state"] is None and "decode failed" in st["error"]
        await h.server.stop()

    asyncio.run(run())


def test_unplayable_audio_is_converted(monkeypatch):
    h = Harness(monkeypatch, audio=("ogg", b"OggS" + b"\x00" * 100))
    converted = []

    async def to_mp3(data, ffmpeg=None):
        converted.append(data[:4])
        return MP3
    monkeypatch.setattr(sp, "to_mp3", to_mp3)

    async def run():
        clip = await h.audio.async_play("kitchen", TTS_ID)
        assert converted == [b"OggS"] and h.sent[0][2]["url"].endswith(f"/audio/{clip}.mp3")

    asyncio.run(run())


def test_too_long_or_empty_audio_is_refused(monkeypatch):
    h = Harness(monkeypatch, audio=("mp3", b"\xff\xfb" * (sp.MAX_BYTES // 2 + 1)))

    async def run():
        with pytest.raises(ValueError, match="too long"):
            await h.audio.async_play("kitchen", TTS_ID)
        assert h.sent == [] and "too long" in h.audio.state("kitchen")["error"]
        h.audio_out = ("mp3", b"")
        with pytest.raises(ValueError, match="no audio"):
            await h.audio.async_play("kitchen", TTS_ID)

    asyncio.run(run())


def test_stop_and_undelivered(monkeypatch):
    h = Harness(monkeypatch)

    async def run():
        clip = await h.audio.async_play("kitchen", TTS_ID)
        h.audio.note_undelivered("kitchen", clip)        # the panel never acknowledged it
        st = h.audio.state("kitchen")
        assert st["state"] is None and st["error"] == "The panel didn't respond"
        clip = await h.audio.async_play("kitchen", TTS_ID)
        assert h.audio.state("kitchen")["error"] is None
        h.audio._check_started("kitchen", clip)          # acknowledged but never played
        assert "didn't play" in h.audio.state("kitchen")["error"]
        clip = await h.audio.async_play("kitchen", TTS_ID)
        await h.report("kitchen", id=clip, state="playing")
        h.audio._expire("kitchen", clip)                 # its "ended" never came: over after KEEP_S anyway
        assert h.audio.state("kitchen")["state"] is None
        await h.audio.async_play("kitchen", TTS_ID)
        await h.audio.async_stop("kitchen")
        assert h.sent[-1] == ("kitchen", "stop_audio", {}) and h.audio.state("kitchen")["state"] is None

    asyncio.run(run())


def test_a_slow_conversion_is_killed(monkeypatch, tmp_path):
    import os
    import stat
    pidfile = tmp_path / "pid"
    fake = tmp_path / "ffmpeg"
    fake.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(sp, "CONVERT_TIMEOUT", 0.5)

    async def run():
        with pytest.raises(ValueError, match="took too long"):
            await sp.to_mp3(b"OggS" + b"\x00" * 100, str(fake))
    asyncio.run(run())
    with pytest.raises(ProcessLookupError):       # gone (killed and reaped), not left blocking on a pipe
        os.kill(int(pidfile.read_text()), 0)


def test_stop_or_unload_while_fetching_cancels_the_clip(monkeypatch):
    h = Harness(monkeypatch)
    import homeassistant.components.tts as tts
    gate = {}

    async def slow_tts(hass, media_id):          # a cloud engine taking its time
        await gate["go"].wait()
        return ("mp3", MP3)
    monkeypatch.setattr(tts, "async_get_media_source_audio", slow_tts, raising=False)
    started = []
    ensure = h.bridge.video._ensure_server

    async def ensure_server():
        started.append(1)
        return await ensure()
    h.bridge.video._ensure_server = ensure_server

    async def run():
        gate["go"] = asyncio.Event()
        play = asyncio.get_running_loop().create_task(h.audio.async_play("kitchen", TTS_ID))
        await asyncio.sleep(0.01)
        st = h.audio.state("kitchen")
        assert (st["state"], st["title"]) == ("loading", "Dinner is ready")   # buffering meanwhile
        await h.audio.async_stop("kitchen")
        gate["go"].set()
        assert await play is None
        assert h.sent == [("kitchen", "stop_audio", {})] and h.audio.state("kitchen")["state"] is None

        gate["go"] = asyncio.Event()
        play = asyncio.get_running_loop().create_task(h.audio.async_play("kitchen", TTS_ID))
        await asyncio.sleep(0.01)
        await h.audio.async_unload()               # integration reloaded meanwhile
        gate["go"].set()
        assert await play is None and started == [] and len(h.sent) == 1

    asyncio.run(run())


def test_timers_scheduled_and_cancelled_on_unload(monkeypatch):
    from custom_components.ha_mqtt_dash.delivery import TTL
    h = Harness(monkeypatch)

    h.audio.hass.loop.call_later.side_effect = lambda *a: MagicMock()   # a handle per timer

    async def run():
        clip = await h.audio.async_play("kitchen", TTS_ID)
        calls = h.audio.hass.loop.call_later.call_args_list
        assert [c.args[0] for c in calls] == [sp.KEEP_S, TTL["play_audio"] + sp.PLAY_TIMEOUT]
        calls[1].args[1]()                         # the start check fires: acknowledged, never played
        assert "didn't play" in h.audio.state("kitchen")["error"] and clip not in h.audio.clips.get("kitchen", {})
        assert len(h.audio._timers) == 1           # the fired one is forgotten
        handle = next(iter(h.audio._timers))
        await h.audio.async_unload()
        handle.cancel.assert_called_once_with()
        assert h.audio._timers == set()

    asyncio.run(run())


def test_size_cap_for_files_and_urls(monkeypatch, tmp_path):
    import aiohttp
    from aiohttp import web
    import homeassistant.components.media_source as ms
    import homeassistant.components.media_player.browse_media as bm
    import homeassistant.helpers.aiohttp_client as hc
    monkeypatch.setattr(sp, "MAX_BYTES", 100_000)
    big = tmp_path / "long.mp3"
    big.write_bytes(MP3 * 2000)
    with pytest.raises(ValueError, match="too long"):
        sp._read_capped(str(big))

    monkeypatch.setattr(ms, "is_media_source_id", lambda m: m.startswith("media-source://"), raising=False)
    monkeypatch.setattr(bm, "async_process_play_media_url", lambda hass, url: url, raising=False)

    async def run():
        sent = []

        async def body(request):
            resp = web.StreamResponse()
            await resp.prepare(request)
            for _ in range(100):                    # 6.4 MB if nobody stopped reading
                sent.append(1)
                await resp.write(b"\xff\xfb" * 32768)
            return resp
        app = web.Application()
        app.router.add_get("/long.mp3", body)
        runner = web.AppRunner(app)
        await runner.setup()
        port = _free_port()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        async with aiohttp.ClientSession() as http:
            monkeypatch.setattr(hc, "async_get_clientsession", lambda hass: http, raising=False)
            audio = sp.PanelAudio(MagicMock(), SimpleNamespace())
            with pytest.raises(ValueError, match="too long"):
                await audio._fetch(f"http://127.0.0.1:{port}/long.mp3", None)
        await runner.cleanup()
        assert len(sent) < 100                       # stopped at the cap, not read to the end

    asyncio.run(run())
