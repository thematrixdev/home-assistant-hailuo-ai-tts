"""Tests for Hailuo AI TTS SSE streaming."""

import asyncio
from dataclasses import dataclass
import json
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _install_ha_stubs() -> None:
    """Install minimal Home Assistant module stubs for standalone unit tests."""
    if "homeassistant" in sys.modules:
        return

    ha = types.ModuleType("homeassistant")
    const_mod = types.ModuleType("homeassistant.const")
    const_mod.Platform = types.SimpleNamespace(TTS="tts")
    components = types.ModuleType("homeassistant.components")
    tts_mod = types.ModuleType("homeassistant.components.tts")
    config_entries = types.ModuleType("homeassistant.config_entries")
    core = types.ModuleType("homeassistant.core")
    exceptions = types.ModuleType("homeassistant.exceptions")
    helpers = types.ModuleType("homeassistant.helpers")
    aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    device_registry = types.ModuleType("homeassistant.helpers.device_registry")
    entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")

    class HomeAssistantError(Exception):
        pass

    @dataclass
    class TTSAudioRequest:
        language: str
        options: dict
        message_gen: object

    @dataclass
    class TTSAudioResponse:
        extension: str
        data_gen: object

    class TextToSpeechEntity:
        def async_write_ha_state(self) -> None:
            pass

    @dataclass
    class Voice:
        voice_id: str
        name: str

    tts_mod.ATTR_VOICE = "voice"
    tts_mod.TTSAudioRequest = TTSAudioRequest
    tts_mod.TTSAudioResponse = TTSAudioResponse
    tts_mod.TextToSpeechEntity = TextToSpeechEntity
    tts_mod.TtsAudioType = tuple[str | None, bytes | None]
    tts_mod.Voice = Voice

    config_entries.ConfigEntry = object
    core.HomeAssistant = object
    core.callback = lambda fn: fn
    exceptions.HomeAssistantError = HomeAssistantError
    aiohttp_client.async_get_clientsession = lambda hass: None
    device_registry.DeviceEntryType = types.SimpleNamespace(SERVICE="service")
    device_registry.DeviceInfo = dict
    entity_platform.AddEntitiesCallback = object

    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.const"] = const_mod
    sys.modules["homeassistant.components"] = components
    sys.modules["homeassistant.components.tts"] = tts_mod
    sys.modules["homeassistant.config_entries"] = config_entries
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.exceptions"] = exceptions
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.aiohttp_client"] = aiohttp_client
    sys.modules["homeassistant.helpers.device_registry"] = device_registry
    sys.modules["homeassistant.helpers.entity_platform"] = entity_platform


_install_ha_stubs()

from custom_components.hailuo_ai_tts.const import (  # noqa: E402
    CONF_API_KEY,
    CONF_CUSTOM_VOICE_ID,
    CONF_CUSTOM_VOICE_NAME,
    CONF_LANGUAGE,
    CONF_MODEL,
    CONF_PITCH,
    CONF_SERVER,
    CONF_SPEED,
    CONF_TEXT_NORMALIZATION,
    CONF_VOICE,
    CONF_VOL,
)
from custom_components.hailuo_ai_tts.tts import HailuoAITTSEntity  # noqa: E402
from homeassistant.components.tts import TTSAudioRequest  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402


class _FakeStreamContent:
    def __init__(self, raw_chunks: list[bytes]) -> None:
        self._raw_chunks = raw_chunks

    async def iter_any(self):
        for chunk in self._raw_chunks:
            yield chunk


class _FakeResponse:
    def __init__(self, raw_chunks: list[bytes]) -> None:
        self.content = _FakeStreamContent(raw_chunks)

    def raise_for_status(self) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_entity() -> HailuoAITTSEntity:
    config = MagicMock()
    config.entry_id = "test_entry"
    config.data = {
        CONF_API_KEY: "test-key",
        CONF_SERVER: "international",
        CONF_MODEL: "speech-2.6-turbo",
        CONF_VOICE: "custom",
        CONF_CUSTOM_VOICE_ID: "voice_123",
        CONF_CUSTOM_VOICE_NAME: "Test Voice",
        CONF_SPEED: 1.0,
        CONF_VOL: 1.0,
        CONF_PITCH: 0,
        CONF_TEXT_NORMALIZATION: False,
        CONF_LANGUAGE: "zh-HK",
    }
    config.options = {}
    return HailuoAITTSEntity(MagicMock(), config)


async def _gen_text(text: str):
    yield text


def _sse_event(obj: dict) -> bytes:
    return f"data: {json.dumps(obj)}\n\n".encode("utf-8")


class TestHailuoTTSStreaming(unittest.IsolatedAsyncioTestCase):
    async def test_streams_chunks_strips_id3_and_skips_duplicate_final(self) -> None:
        entity = _make_entity()

        # ID3v2.4 header (10 bytes + 4 bytes payload) followed by fake MP3 frame
        id3_header = b"ID3\x04\x00\x00\x00\x00\x00\x04TEST"
        mp3_part1 = b"\xff\xfb\x90\x00part1"
        mp3_part2 = b"\xff\xfb\x90\x00part2"

        ev1 = _sse_event(
            {
                "data": {"audio": (id3_header + mp3_part1).hex(), "status": 1},
                "base_resp": {"status_code": 0, "status_msg": ""},
            }
        )
        ev2 = _sse_event(
            {
                "data": {"audio": mp3_part2.hex(), "status": 1},
                "base_resp": {"status_code": 0, "status_msg": ""},
            }
        )
        # Even if API ignores exclude_aggregated_audio, final status=2 must not duplicate
        ev3 = _sse_event(
            {
                "data": {"audio": (mp3_part1 + mp3_part2).hex(), "status": 2},
                "base_resp": {"status_code": 0, "status_msg": ""},
            }
        )

        # Split ev1 across two raw reads to verify partial-line buffering
        raw_reads = [ev1[:25], ev1[25:] + ev2, ev3]

        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse(raw_reads)

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            req = TTSAudioRequest(
                language="zh-HK",
                options={},
                message_gen=_gen_text("你好"),
            )
            resp = await entity.async_stream_tts_audio(req)
            self.assertEqual(resp.extension, "mp3")
            chunks = [c async for c in resp.data_gen]

        self.assertEqual(chunks, [mp3_part1, mp3_part2])
        sent_json = fake_session.post.call_args.kwargs["json"]
        self.assertTrue(sent_json["stream"])
        self.assertEqual(
            sent_json["stream_options"],
            {"exclude_aggregated_audio": True},
        )
        self.assertEqual(sent_json["audio_setting"], {"format": "mp3"})

    async def test_single_final_chunk_without_intermediate_still_yields(self) -> None:
        entity = _make_entity()
        mp3_only = b"\xff\xfb\x90\x00only"
        ev = _sse_event(
            {
                "data": {"audio": mp3_only.hex(), "status": 2},
                "base_resp": {"status_code": 0, "status_msg": ""},
            }
        )
        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse([ev])

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            req = TTSAudioRequest(
                language="zh-HK",
                options={},
                message_gen=_gen_text("短"),
            )
            resp = await entity.async_stream_tts_audio(req)
            chunks = [c async for c in resp.data_gen]

        self.assertEqual(chunks, [mp3_only])

    async def test_api_error_in_sse_raises_ha_error(self) -> None:
        entity = _make_entity()
        ev = _sse_event(
            {
                "data": {},
                "base_resp": {"status_code": 1004, "status_msg": "invalid api key"},
            }
        )
        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse([ev])

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            req = TTSAudioRequest(
                language="zh-HK",
                options={},
                message_gen=_gen_text("test"),
            )
            resp = await entity.async_stream_tts_audio(req)
            with self.assertRaisesRegex(HomeAssistantError, "invalid api key"):
                _ = [c async for c in resp.data_gen]

    async def test_empty_stream_raises_ha_error(self) -> None:
        entity = _make_entity()
        ev = _sse_event(
            {
                "data": {"audio": "", "status": 2},
                "base_resp": {"status_code": 0, "status_msg": ""},
            }
        )
        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse([ev])

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            req = TTSAudioRequest(
                language="zh-HK",
                options={},
                message_gen=_gen_text("test"),
            )
            resp = await entity.async_stream_tts_audio(req)
            with self.assertRaisesRegex(HomeAssistantError, "No audio data"):
                _ = [c async for c in resp.data_gen]

    async def test_id3_only_first_chunk_and_split_id3_across_chunks(self) -> None:
        entity = _make_entity()
        id3_header = b"ID3\x04\x00\x00\x00\x00\x00\x06ABCDEF"
        mp3_frame = b"\xff\xfb\x90\x00audio"

        # Case 1: ID3 tag split across two SSE events
        events = [
            _sse_event({"data": {"audio": id3_header[:8].hex(), "status": 1}, "base_resp": {"status_code": 0}}),
            _sse_event({"data": {"audio": (id3_header[8:] + mp3_frame).hex(), "status": 1}, "base_resp": {"status_code": 0}}),
            _sse_event({"data": {"audio": "", "status": 2}, "base_resp": {"status_code": 0}}),
        ]
        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse(events)

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            resp = await entity.async_stream_tts_audio(
                TTSAudioRequest(language="zh-HK", options={}, message_gen=_gen_text("split"))
            )
            chunks = [c async for c in resp.data_gen]
        self.assertEqual(chunks, [mp3_frame])

        # Case 2: First event is purely ID3, second event has MP3
        events2 = [
            _sse_event({"data": {"audio": id3_header.hex(), "status": 1}, "base_resp": {"status_code": 0}}),
            _sse_event({"data": {"audio": mp3_frame.hex(), "status": 1}, "base_resp": {"status_code": 0}}),
            _sse_event({"data": {"audio": "", "status": 2}, "base_resp": {"status_code": 0}}),
        ]
        fake_session.post.return_value = _FakeResponse(events2)
        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            resp = await entity.async_stream_tts_audio(
                TTSAudioRequest(language="zh-HK", options={}, message_gen=_gen_text("id3-only-first"))
            )
            chunks = [c async for c in resp.data_gen]
        self.assertEqual(chunks, [mp3_frame])

        # Case 3: Entire stream is only an ID3 tag -> raises no audio error
        events3 = [
            _sse_event({"data": {"audio": id3_header.hex(), "status": 1}, "base_resp": {"status_code": 0}}),
            _sse_event({"data": {"audio": "", "status": 2}, "base_resp": {"status_code": 0}}),
        ]
        fake_session.post.return_value = _FakeResponse(events3)
        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            resp = await entity.async_stream_tts_audio(
                TTSAudioRequest(language="zh-HK", options={}, message_gen=_gen_text("id3-only"))
            )
            with self.assertRaisesRegex(HomeAssistantError, "No audio data"):
                _ = [c async for c in resp.data_gen]

        # Case 4: ID3-only intermediate followed by terminal MP3 audio
        events4 = [
            _sse_event({"data": {"audio": id3_header.hex(), "status": 1}, "base_resp": {"status_code": 0}}),
            _sse_event({"data": {"audio": (id3_header + mp3_frame).hex(), "status": 2}, "base_resp": {"status_code": 0}}),
        ]
        fake_session.post.return_value = _FakeResponse(events4)
        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            resp = await entity.async_stream_tts_audio(
                TTSAudioRequest(language="zh-HK", options={}, message_gen=_gen_text("id3-then-final"))
            )
            chunks = [c async for c in resp.data_gen]
        self.assertEqual(chunks, [mp3_frame])

    async def test_truncated_stream_without_terminal_status_raises(self) -> None:
        entity = _make_entity()
        ev = _sse_event(
            {
                "data": {"audio": b"\xff\xfb\x90\x00partial".hex(), "status": 1},
                "base_resp": {"status_code": 0, "status_msg": ""},
            }
        )
        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse([ev])

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            resp = await entity.async_stream_tts_audio(
                TTSAudioRequest(language="zh-HK", options={}, message_gen=_gen_text("trunc"))
            )
            with self.assertRaisesRegex(HomeAssistantError, "terminal event"):
                _ = [c async for c in resp.data_gen]

    async def test_plain_json_error_on_http_200_surfaces_message(self) -> None:
        entity = _make_entity()
        raw = json.dumps(
            {"base_resp": {"status_code": 2013, "status_msg": "insufficient balance"}},
            indent=2,
        ).encode("utf-8")
        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse([raw])

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            resp = await entity.async_stream_tts_audio(
                TTSAudioRequest(language="zh-HK", options={}, message_gen=_gen_text("err"))
            )
            with self.assertRaisesRegex(HomeAssistantError, "insufficient balance"):
                _ = [c async for c in resp.data_gen]

    async def test_oversized_sse_line_fragmented_reads(self) -> None:
        entity = _make_entity()
        big_audio = b"\xff\xfb" + (b"\x55" * 90000)
        ev1 = _sse_event(
            {"data": {"audio": big_audio.hex(), "status": 1}, "base_resp": {"status_code": 0}}
        )
        ev2 = _sse_event(
            {"data": {"audio": "", "status": 2}, "base_resp": {"status_code": 0}}
        )
        payload = ev1 + ev2
        raw_reads = [payload[i : i + 4096] for i in range(0, len(payload), 4096)]

        fake_session = MagicMock()
        fake_session.post.return_value = _FakeResponse(raw_reads)

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            resp = await entity.async_stream_tts_audio(
                TTSAudioRequest(language="zh-HK", options={}, message_gen=_gen_text("big"))
            )
            chunks = [c async for c in resp.data_gen]
        self.assertEqual(b"".join(chunks), big_audio)

    async def test_non_streaming_fallback_strips_id3(self) -> None:
        entity = _make_entity()
        id3_header = b"ID3\x04\x00\x00\x00\x00\x00\x04TEST"
        mp3_body = b"\xff\xfb\x90\x00body"

        class _FakeJsonResponse:
            def raise_for_status(self) -> None:
                pass

            async def json(self):
                return {
                    "base_resp": {"status_code": 0, "status_msg": ""},
                    "extra_info": {"audio_format": "mp3"},
                    "data": {"audio": (id3_header + mp3_body).hex()},
                }

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        fake_session = MagicMock()
        fake_session.post.return_value = _FakeJsonResponse()

        with patch(
            "custom_components.hailuo_ai_tts.tts.async_get_clientsession",
            return_value=fake_session,
        ):
            fmt, audio = await entity.async_get_tts_audio("hi", "zh-HK", {})

        self.assertEqual(fmt, "mp3")
        self.assertEqual(audio, mp3_body)


if __name__ == "__main__":
    unittest.main()
