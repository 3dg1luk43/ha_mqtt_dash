# Announcements and text-to-speech

Each panel has a **Speaker** media player (`media_player.<panel>_speaker`). It is a text-to-speech target: Home Assistant wakes a sleeping panel, the panel speaks, and then goes back to sleep.

```yaml
action: tts.speak
target:
  entity_id: tts.piper            # any TTS engine
data:
  media_player_entity_id: media_player.kitchen_speaker
  message: Dinner is ready
```

It also plays short sounds: `media_player.play_media` with an audio file from the media library or a URL (up to 8 MB). **Stop** ends the current announcement and drops the ones waiting.

Requires the iPad app 0.6.2 or newer. An older app takes the request but plays nothing; the entity then reports an error after about three minutes.

## How it works

1. Home Assistant gets the audio itself: a TTS message straight from the TTS engine (MP3), a media-library file from disk, a URL over HTTP. Formats the iPad can't play (Ogg, FLAC, WebM) are converted to MP3 with ffmpeg.
2. It serves the clip to the panel from the video server on port **8765** (plain HTTP, LAN only, the same requirement as [video](video.md)): the panel can't reach Home Assistant's own port, and iOS 5 can't fetch most HTTPS.
3. The request reaches the panel like a video does (see [Delivery](mqtt_topics.md#delivery)): re-sent until the panel confirms it, the panel asked to wake after 4 s and, if it has a charger plug in Battery care, woken by power after 12 s. An announcement that hasn't reached the panel within 2 minutes is dropped.
4. The panel plays announcements one after another, in the order they were sent, and reports each one back (the entity shows **Playing** with the message as title, then **Idle**).

## On the panel

- **Sleep:** a panel woken for an announcement locks again a few seconds after the last one, unless someone touched it, **Keep awake** is on, a timer runs or rings, or a video plays. A panel that was already awake follows its normal sleep rules. The screen never locks in the middle of an announcement.
- **Video and casting:** a playing video (also one cast from the YouTube app) pauses for the announcement and continues afterwards; the phone shows it paused meanwhile. A video started during an announcement waits for its end.
- **Timers:** keep running; an alarm that rings keeps ringing, its beeps alongside the announcement.
- **Volume:** the iPad's own volume (hardware buttons, or the slider in a Video card). The speaker plays even with the iPad's mute switch on.
