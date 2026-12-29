from __future__ import annotations
from ..const import CONF_DEVICES
from ..entities.speaker import PanelSpeaker
from ..entities.video_player import PanelVideoPlayer


async def async_setup_entry(hass, entry, async_add_entities):
    data = entry.options or entry.data or {}
    ids = [d["device_id"] for d in (data.get(CONF_DEVICES) or []) if isinstance(d, dict) and d.get("device_id")]
    ents = [PanelVideoPlayer(hass, entry, did) for did in ids] + [PanelSpeaker(hass, entry, did) for did in ids]
    async_add_entities(ents, update_before_add=False)
