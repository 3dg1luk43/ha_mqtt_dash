"""Per-panel "Speaker" media player: announcements and short sounds on the panel.

The target for ``tts.speak`` (and ``media_player.play_media`` with an audio
file, a media-library item or a URL). A sleeping panel is woken for it; once
the announcement is over the panel goes back to sleep unless it's in use, keeps
awake, runs a timer or plays a video. A playing video pauses meanwhile.
See speaker.py.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from homeassistant.components import media_source  # type: ignore
from homeassistant.components.media_player import (  # type: ignore
    MediaPlayerDeviceClass, MediaPlayerEntity, MediaPlayerEntityFeature, MediaPlayerState, MediaType,
)
from homeassistant.core import callback  # type: ignore
from homeassistant.exceptions import HomeAssistantError  # type: ignore
from homeassistant.helpers.dispatcher import async_dispatcher_connect  # type: ignore
from homeassistant.helpers.entity import DeviceInfo  # type: ignore

from ..const import DOMAIN
from ..speaker import SIGNAL_AUDIO_UPDATED


class PanelSpeaker(MediaPlayerEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "speaker"
    _attr_should_poll = False
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_media_content_type = MediaType.MUSIC
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
        | MediaPlayerEntityFeature.STOP | MediaPlayerEntityFeature.BROWSE_MEDIA
    )

    def __init__(self, hass, entry, device_id: str) -> None:
        self._hass, self._entry, self._device_id = hass, entry, device_id
        self._attr_unique_id = f"{DOMAIN}:{device_id}:speaker"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)}, name=device_id)

    @property
    def _audio(self):
        b = self._hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        return getattr(b, "audio", None)

    @property
    def _st(self) -> Dict[str, Any]:
        a = self._audio
        return a.state(self._device_id) if a else {}

    async def async_added_to_hass(self) -> None:
        @callback
        def _upd(device_id: str) -> None:
            if device_id == self._device_id:
                self.async_write_ha_state()
        self.async_on_remove(async_dispatcher_connect(self._hass, SIGNAL_AUDIO_UPDATED, _upd))

    @property
    def state(self) -> MediaPlayerState:
        s = self._st.get("state")
        if s == "playing":
            return MediaPlayerState.PLAYING
        return MediaPlayerState.BUFFERING if s == "loading" else MediaPlayerState.IDLE

    @property
    def media_title(self) -> Optional[str]:
        return self._st.get("title")

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        st = self._st
        return {k: st[k] for k in ("queued", "error") if st.get(k)}

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        extra = kwargs.get("extra") or {}
        title = extra.get("title") if isinstance(extra, dict) else None
        if not self._audio:
            raise HomeAssistantError("The panel's speaker isn't ready")
        try:
            await self._audio.async_play(self._device_id, media_id, entity_id=self.entity_id, title=title)
        except HomeAssistantError:
            raise
        except Exception as err:
            raise HomeAssistantError(f"Can't play this on the panel: {str(err) or type(err).__name__}") from err

    async def async_media_stop(self) -> None:
        if self._audio:
            await self._audio.async_stop(self._device_id)

    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        return await media_source.async_browse_media(
            self._hass, media_content_id,
            content_filter=lambda item: item.media_content_type.startswith("audio"),
        )
