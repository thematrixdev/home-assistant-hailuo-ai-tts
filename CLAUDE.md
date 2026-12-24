# home-assistant-hailuo-ai-tts

Home Assistant HACS custom integration for MiniMax / Hailuo AI Text-to-Speech (`t2a_v2`).

## Architecture

- `custom_components/hailuo_ai_tts/const.py`: API endpoints (`api.minimax.io/v1/t2a_v2`, `api.minimaxi.com/v1/t2a_v2`), models, voices, language mappings, config keys.
- `custom_components/hailuo_ai_tts/config_flow.py`: UI config and options flow.
- `custom_components/hailuo_ai_tts/tts.py`: `HailuoAITTSEntity` implementing:
  - `async_stream_tts_audio()`: primary streaming path using MiniMax `t2a_v2` SSE (`stream: true`, `stream_options.exclude_aggregated_audio: true`, `audio_setting.format: "mp3"`). Streams decoded MP3 chunks via `response.content.iter_any()` (avoiding aiohttp's 64 KB `readline` cap) and strips leading ID3 tags on the first chunk for HomePod compatibility.
  - `async_get_tts_audio()`: non-streaming fallback for direct callers.
  - Uses Home Assistant's shared `async_get_clientsession(self.hass)`.

## Testing

```bash
python3 -m unittest discover -s tests -v
```
