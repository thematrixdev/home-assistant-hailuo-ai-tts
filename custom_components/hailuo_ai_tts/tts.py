"""
Setting up TTS entity.
"""
from collections.abc import AsyncGenerator
import asyncio
import binascii
import json
import logging
from typing import Any

import aiohttp
from homeassistant.components.tts import (
    ATTR_VOICE,
    TTSAudioRequest,
    TTSAudioResponse,
    TextToSpeechEntity,
    TtsAudioType,
    Voice,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    API_ENDPOINT_INTERNATIONAL,
    API_ENDPOINT_CHINA,
    CONF_API_KEY,
    CONF_SERVER,
    CONF_MODEL,
    CONF_SPEED,
    CONF_VOL,
    CONF_PITCH,
    CONF_VOICE,
    CONF_VOICE_NAME,
    CONF_CUSTOM_VOICE_ID,
    CONF_CUSTOM_VOICE_NAME,
    CONF_EMOTION,
    CONF_TEXT_NORMALIZATION,
    CONF_LANGUAGE,
    LANGUAGE_MAPPINGS,
    MODELS,
    get_language_api_value,
    get_language_display_name,
    TTS_VOICES,
)

_LOGGER = logging.getLogger(__name__)


def _strip_mp3_id3(audio_data: bytes) -> bytes:
    """Remove leading ID3 metadata from MP3 data."""
    while len(audio_data) >= 10 and audio_data[:3] == b"ID3":
        size = (
            ((audio_data[6] & 0x7F) << 21)
            | ((audio_data[7] & 0x7F) << 14)
            | ((audio_data[8] & 0x7F) << 7)
            | (audio_data[9] & 0x7F)
        )
        offset = 10 + size
        if audio_data[5] & 0x10:
            offset += 10
        if offset > len(audio_data):
            break
        audio_data = audio_data[offset:]
    return audio_data


class _LeadingID3Stripper:
    """Incrementally strip leading ID3v2 tags across streamed MP3 chunks."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._done = False

    def feed(self, chunk: bytes) -> bytes:
        """Feed bytes and return any audio bytes ready to emit."""
        if self._done:
            return chunk

        self._buf.extend(chunk)
        while self._buf:
            if len(self._buf) < 3:
                if b"ID3".startswith(bytes(self._buf)):
                    return b""
                self._done = True
                out = bytes(self._buf)
                self._buf.clear()
                return out

            if self._buf[:3] != b"ID3":
                self._done = True
                out = bytes(self._buf)
                self._buf.clear()
                return out

            if len(self._buf) < 10:
                return b""

            size = (
                ((self._buf[6] & 0x7F) << 21)
                | ((self._buf[7] & 0x7F) << 14)
                | ((self._buf[8] & 0x7F) << 7)
                | (self._buf[9] & 0x7F)
            )
            offset = 10 + size
            if self._buf[5] & 0x10:
                offset += 10
            if len(self._buf) < offset:
                return b""

            del self._buf[:offset]

        return b""

    def flush(self) -> bytes:
        """Flush any remaining non-ID3 bytes at EOF."""
        if self._done or not self._buf:
            return b""
        if self._buf[:3] == b"ID3" or b"ID3".startswith(bytes(self._buf)):
            self._buf.clear()
            return b""
        out = bytes(self._buf)
        self._buf.clear()
        return out


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Hailuo AI TTS entry."""
    async_add_entities([
        HailuoAITTSEntity(
            hass,
            config_entry,
        )
    ])

class HailuoAITTSEntity(TextToSpeechEntity):
    """The Hailuo AI TTS entity."""

    _attr_supported_options = [ATTR_VOICE]

    def __init__(self, hass, config):
        """Initialize TTS entity."""
        self.hass = hass
        self._config = config
        self._attr_unique_id = config.entry_id
        self.entity_id = f"tts.{DOMAIN}_{config.entry_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._attr_unique_id)},
            entry_type=DeviceEntryType.SERVICE,
        )
        self._update_from_config()
        config.add_update_listener(self._handle_config_update)

    def _update_from_config(self) -> None:
        """Update local variables from config entry."""
        data = {
            **self._config.data,
            **self._config.options
        }
        self._api_key = data[CONF_API_KEY]
        self._server = data[CONF_SERVER]
        self._model = data[CONF_MODEL]
        self._voice = data[CONF_VOICE]
        self._custom_voice_id = data[CONF_CUSTOM_VOICE_ID]
        self._custom_voice_name = data[CONF_CUSTOM_VOICE_NAME]
        self._speed = data[CONF_SPEED]
        self._vol = data[CONF_VOL]
        self._pitch = data[CONF_PITCH]
        self._emotion = data.get(CONF_EMOTION)
        self._text_normalization = data[CONF_TEXT_NORMALIZATION]
        self._language = data[CONF_LANGUAGE]

        language_name = get_language_display_name(self._language)
        voice_name = data.get(CONF_VOICE_NAME, self._voice)
        if self._custom_voice_id:
            voice_name = data.get(CONF_CUSTOM_VOICE_NAME, self._custom_voice_id)
        model_name = MODELS.get(self._model, self._model)
        self._attr_name = f"Hailuo AI TTS ({language_name}, {voice_name}, {model_name})"

    async def _handle_config_update(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Handle config update."""
        self._update_from_config()
        self.async_write_ha_state()

    @property
    def default_language(self):
        """Return the default language."""
        return self._language

    @property
    def supported_languages(self):
        """Return the list of supported languages."""
        return list(LANGUAGE_MAPPINGS.keys())

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice]:
        """Return a list of supported voices for a language."""
        _LOGGER.debug("Supported voices for language: %s", language)
        voices = TTS_VOICES.get(language, {})
        voice_list = [Voice(voice_id, display_name) for voice_id, display_name in voices.items()]
        if hasattr(self, '_custom_voice_id') and self._custom_voice_id:
            voice_list.append(Voice(
                voice_id=self._custom_voice_id,
                name=self._custom_voice_name
            ))

        _LOGGER.debug("Voice list: %s", voice_list)
        
        return voice_list

    @property
    def name(self):
        """Return name of entity."""
        return self._attr_name

    def _build_request(
        self,
        message: str,
        language: str,
        *,
        stream: bool = False,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """Build API endpoint, headers, and JSON payload."""
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }

        if self._voice == "custom" and self._custom_voice_id != "":
            voice_id = self._custom_voice_id
        elif self._voice != "custom":
            voice_id = self._voice
        else:
            voice_id = list(TTS_VOICES[language].keys())[0]

        data: dict[str, Any] = {
            "text": message,
            "model": self._model,
            "voice_setting": {
                "voice_id": voice_id,
            },
            "language_boost": get_language_api_value(language or self._language),
        }

        if self._speed != 1:
            data["voice_setting"]["speed"] = self._speed

        if self._vol != 1:
            data["voice_setting"]["vol"] = self._vol

        if self._pitch != 0:
            data["voice_setting"]["pitch"] = self._pitch

        if self._emotion:
            data["voice_setting"]["emotion"] = self._emotion

        if self._text_normalization:
            data["voice_setting"]["text_normalization"] = self._text_normalization

        if stream:
            data["stream"] = True
            data["stream_options"] = {
                "exclude_aggregated_audio": True,
            }
            data["audio_setting"] = {
                "format": "mp3",
            }

        endpoint = (
            API_ENDPOINT_INTERNATIONAL
            if self._server == "international"
            else API_ENDPOINT_CHINA
        )
        return endpoint, headers, data

    async def async_stream_tts_audio(
        self,
        request: TTSAudioRequest,
    ) -> TTSAudioResponse:
        """Stream TTS audio from the MiniMax t2a_v2 SSE endpoint."""
        message = "".join([chunk async for chunk in request.message_gen])
        return TTSAudioResponse(
            "mp3",
            self._async_stream_mp3_chunks(message, request.language),
        )

    async def _async_stream_mp3_chunks(
        self,
        message: str,
        language: str,
    ) -> AsyncGenerator[bytes]:
        """Yield decoded MP3 chunks from MiniMax SSE stream."""
        endpoint, headers, data = self._build_request(
            message,
            language,
            stream=True,
        )
        _LOGGER.debug("Streaming request endpoint: %s", endpoint)
        _LOGGER.debug("Streaming request data: %s", data)

        session = async_get_clientsession(self.hass)
        id3_stripper = _LeadingID3Stripper()
        saw_sse_event = False
        yielded_any = False
        buffer = b""
        non_sse_lines: list[str] = []

        def _check_payload(payload: dict[str, Any]) -> tuple[bytes | None, bool]:
            base_resp = payload.get("base_resp") or {}
            if base_resp.get("status_code", 0) != 0:
                raise HomeAssistantError(
                    base_resp.get("status_msg", "Unknown API error")
                )

            event_data = payload.get("data") or {}
            status = event_data.get("status")
            hex_audio = event_data.get("audio") or ""

            audio_chunk: bytes | None = None
            if hex_audio and (status != 2 or not yielded_any):
                audio_chunk = id3_stripper.feed(binascii.unhexlify(hex_audio))

            return audio_chunk, status == 2

        def _extract_chunk(line_bytes: bytes) -> tuple[bytes | None, bool]:
            nonlocal saw_sse_event
            line_str = line_bytes.decode("utf-8", errors="replace").strip()
            if not line_str:
                return None, False

            if line_str.startswith("data:"):
                saw_sse_event = True
                payload_str = line_str[5:].strip()
                if not payload_str:
                    return None, False
                return _check_payload(json.loads(payload_str))

            if not saw_sse_event:
                non_sse_lines.append(line_str)
            return None, False

        try:
            async with session.post(
                endpoint,
                headers=headers,
                json=data,
                timeout=aiohttp.ClientTimeout(total=60, sock_read=30),
            ) as response:
                response.raise_for_status()
                finished = False

                async for raw in response.content.iter_any():
                    buffer += raw
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        chunk, is_final = _extract_chunk(line)
                        if chunk:
                            yielded_any = True
                            yield chunk
                        if is_final:
                            finished = True
                            break
                    if finished:
                        break

                if not finished and buffer.strip():
                    chunk, is_final = _extract_chunk(buffer)
                    if chunk:
                        yielded_any = True
                        yield chunk
                    if is_final:
                        finished = True

            if not saw_sse_event and non_sse_lines:
                raw_body = "\n".join(non_sse_lines).strip()
                if raw_body.startswith("{"):
                    chunk, is_final = _check_payload(json.loads(raw_body))
                    if chunk:
                        yielded_any = True
                        yield chunk
                    if is_final:
                        finished = True

            tail = id3_stripper.flush()
            if tail:
                yielded_any = True
                yield tail

            if not finished:
                raise HomeAssistantError(
                    "TTS stream ended before terminal event"
                )

            if not yielded_any:
                raise HomeAssistantError("No audio data received from Hailuo AI TTS")

        except asyncio.CancelledError:
            _LOGGER.debug("TTS streaming task was cancelled")
            raise
        except HomeAssistantError:
            raise
        except aiohttp.ClientError as exc:
            _LOGGER.error("Error communicating with API: %s", exc)
            raise HomeAssistantError(f"API request failed: {exc}") from exc
        except Exception as exc:
            _LOGGER.error("Unexpected error during TTS streaming: %s", exc)
            raise HomeAssistantError(str(exc)) from exc

    async def async_get_tts_audio(
        self,
        message: str,
        language: str,
        options: dict[str, Any],
    ) -> TtsAudioType:
        """Load TTS audio file from the engine."""
        try:
            endpoint, headers, data = self._build_request(
                message,
                language,
                stream=False,
            )
            _LOGGER.debug("Request endpoint: %s", endpoint)
            _LOGGER.debug("Request data: %s", data)

            session = async_get_clientsession(self.hass)
            async with session.post(
                endpoint,
                headers=headers,
                json=data,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                response.raise_for_status()
                response_json = await response.json()

                _LOGGER.debug("API Response: %s", {
                    **response_json,
                    "data": {
                        **response_json.get("data", {}),
                        "audio": "[REDACTED]" if "audio" in response_json.get("data", {}) else None,
                    },
                })

                if response_json["base_resp"]["status_code"] != 0:
                    raise RuntimeError(response_json["base_resp"]["status_msg"])

                audio_format = response_json["extra_info"]["audio_format"]
                audio_data = binascii.unhexlify(response_json["data"]["audio"])
                if audio_format == "mp3":
                    audio_data = _strip_mp3_id3(audio_data)
                return (audio_format, audio_data)

        except asyncio.CancelledError:
            _LOGGER.debug("TTS task was cancelled")
            raise
        except aiohttp.ClientError as exc:
            _LOGGER.error("Error communicating with API: %s", exc)
            raise HomeAssistantError(f"API request failed: {exc}") from exc
        except Exception as exc:
            _LOGGER.error("Unexpected error during TTS generation: %s", exc)
            raise HomeAssistantError(str(exc)) from exc
