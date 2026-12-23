"""End-to-end tests against a fake audio.cpp server."""

import asyncio
from collections.abc import AsyncGenerator
import copy
import io
import itertools
import shutil
import sys
from urllib.parse import urlsplit
import wave

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
import pytest_socket

from custom_components.audiocpp import api
from custom_components.audiocpp.api import AudioCppConnectionError, normalize_url
from custom_components.audiocpp.const import DOMAIN
from custom_components.audiocpp.diagnostics import (
    _redact_server,
    async_get_config_entry_diagnostics,
)
from custom_components.audiocpp.tests.fake_server import (
    PARAMS,
    SAMPLE_RATE,
    SPECS,
    FakeAudioCpp,
)
from custom_components.audiocpp.tts import _take_sentences
from homeassistant.components import stt, tts
from homeassistant.components.tts import TTSAudioRequest
from homeassistant.components.tts.const import DATA_TTS_MANAGER
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations, socket_enabled):
    """Load custom_components/ and allow loopback sockets in every test."""


@pytest.fixture
async def fake() -> AsyncGenerator[tuple[FakeAudioCpp, str]]:
    """Run the fake audio.cpp server; yield it with its URL."""
    server_state = FakeAudioCpp()
    server = TestServer(server_state.app, host="127.0.0.1")
    await server.start_server()
    # Pasting the OpenAI-style base URL must work too.
    yield server_state, str(server.make_url("/v1/"))
    await server.close()


@pytest.fixture
def unix_sockets() -> None:
    """Also allow connecting to Unix sockets (the harness allows 127.0.0.1 only)."""
    pytest_socket.socket_allow_hosts(["127.0.0.1"], allow_unix_socket=True)


@pytest.fixture
async def fake_unix(tmp_path, unix_sockets) -> AsyncGenerator[tuple[FakeAudioCpp, str]]:
    """Run the fake server on a Unix-domain socket; yield it with its URL."""
    server_state = FakeAudioCpp()
    runner = web.AppRunner(server_state.app)
    await runner.setup()
    path = tmp_path / "audiocpp.sock"
    await web.UnixSite(runner, str(path)).start()
    yield server_state, f"unix:{path}"
    await runner.cleanup()


async def _add_server(hass: HomeAssistant, url: str):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": url}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entry = hass.config_entries.async_get_entry(result["result"].entry_id)
    assert entry.data["url"] == normalize_url(url)
    assert not entry.data["url"].endswith("/v1")
    return entry


async def _add_engine(hass, entry, kind: str, model: str, settings: dict):
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, kind), context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "model"
    listed = [
        o["value"] for o in result["data_schema"].schema["model"].config["options"]
    ]
    expected = {
        "tts": ["kitt-en", "kokoro", "chatterbox-italian", "voxcpm2"],
        "stt": [
            "nemotron-stream",
            "parakeet",
            "nemotron-transcribe",
            "gigaam-stream",
        ],
    }
    assert listed == expected[kind]
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"model": model}
    )
    assert result["step_id"] == "settings", result
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    await hass.async_block_till_done()
    return result


async def _settings_schema(hass, entry, kind: str, model: str) -> dict:
    """Open a new engine's settings step for ``model``; return its schema."""
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, kind), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"model": model}
    )
    return result["data_schema"].schema


def _entity(hass, domain_component, platform: str, subentry_id: str):
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, subentry_id)
    assert entity_id, f"no {platform} entity for {subentry_id}"
    return hass.data[domain_component].get_entity(entity_id)


def _metadata(language: str) -> stt.SpeechMetadata:
    """16 kHz mono 16-bit PCM, as Assist sends it."""
    return stt.SpeechMetadata(
        language=language,
        format=stt.AudioFormats.WAV,
        codec=stt.AudioCodecs.PCM,
        bit_rate=stt.AudioBitRates.BITRATE_16,
        sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
        channel=stt.AudioChannels.CHANNEL_MONO,
    )


def _subentry(entry, kind) -> ConfigSubentry:
    return next(s for s in entry.subentries.values() if s.subentry_type == kind)


async def _text(*chunks: str) -> AsyncGenerator[str]:
    for chunk in chunks:
        yield chunk


async def _collect(response) -> bytes:
    return b"".join([chunk async for chunk in response.data_gen])


def _expected_pcm(text: str) -> bytes:
    return b"".join(ord(ch).to_bytes(2, "little", signed=True) for ch in text)


def _frames(wav_bytes: bytes) -> bytes:
    """Return the PCM of a WAV, whatever chunks ffmpeg wrote before the data."""
    data = wav_bytes.index(b"data") + 8
    return wav_bytes[data:]


def test_sentence_split() -> None:
    """Test splitting text into sentences for streaming."""
    sentences, rest = _take_sentences(
        "Hi. This is the first full sentence. Version 3.5 ships now! And more"
    )
    # "Hi." is too short alone, so it joins the next sentence; "3.5" is not a break.
    assert sentences == [
        "Hi. This is the first full sentence.",
        "Version 3.5 ships now!",
    ]
    assert rest == "And more"


async def test_server_flow_errors(hass: HomeAssistant) -> None:
    """Test the server step's errors in the config flow."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "ftp://nope"}
    )
    assert result["errors"] == {"url": "invalid_url"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "http://127.0.0.1:1"}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "http://user:secret@127.0.0.1:8080"}
    )
    assert result["errors"] == {"url": "invalid_url"}
    # A Unix socket needs an absolute file path.
    for url in ("unix:audiocpp.sock", "unix:/run/audiocpp/", "unix:"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"url": url}
        )
        assert result["errors"] == {"url": "invalid_url"}, url


def test_normalize_url() -> None:
    """Test which server URLs are accepted and how they are stored."""
    assert normalize_url(" http://h:8080/v1/ ") == "http://h:8080"
    assert normalize_url("https://h/audio/") == "https://h/audio"
    assert normalize_url(" unix:/run/audiocpp.sock ") == "unix:/run/audiocpp.sock"
    nul_in_path = "unix:/a" + chr(0) + "b"
    for url in ("ftp://h", "http://", "unix:x.sock", "unix:/run/", nul_in_path):
        with pytest.raises(ValueError):
            normalize_url(url)


@pytest.mark.skipif(sys.platform == "win32", reason="no Unix-domain sockets")
async def test_unix_socket_server(hass: HomeAssistant, fake_unix) -> None:
    """Test a server reached over a Unix-domain socket (audio.cpp v0.9.7+)."""
    server, url = fake_unix
    entry = await _add_server(hass, url)
    assert entry.data == {"url": url}
    assert entry.title == f"audio.cpp ({url})"
    entity = await _tts_entity(
        hass,
        entry,
        "kokoro",
        {"name": "Kokoro", "languages": ["en"], "split_sentences": False},
    )
    server.speech_requests.clear()
    audio = await _speak(entity, voice="alba")
    assert audio[44:] == _expected_pcm("Hello there.")
    assert [r["model"] for r in server.speech_requests] == ["kokoro"]

    # The client's own socket session closes with the entry.
    session = entry.runtime_data._session  # noqa: SLF001 (no public handle)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert session.closed


@pytest.mark.skipif(sys.platform == "win32", reason="no Unix-domain sockets")
async def test_unix_socket_missing(hass: HomeAssistant, tmp_path, unix_sockets) -> None:
    """Test a socket path nothing listens on is a connection error."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": f"unix:{tmp_path / 'none.sock'}"}
    )
    assert result["errors"] == {"base": "cannot_connect"}


def test_diagnostics_redact_unix_socket() -> None:
    """Test that diagnostics hide a socket path as they hide a host."""
    url = "unix:/run/audiocpp/server.sock"
    message = (
        f"Error talking to audio.cpp at {url}: Cannot connect to unix socket "
        "/run/audiocpp/server.sock ssl:default [No such file or directory]"
    )
    redacted = _redact_server(message, url)
    assert "/run/audiocpp" not in redacted
    assert redacted.count("**REDACTED**") == 2


async def test_reconfigure_keeps_api_key(hass: HomeAssistant, fake) -> None:
    """Test that reconfiguring keeps the API key."""
    _, url = fake
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": url, "api_key": "proxy-token"}
    )
    entry = result["result"]
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    # The stored secret is not sent back to pre-fill the form.
    assert "proxy-token" not in str(result["data_schema"].schema)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": url}
    )
    assert result["reason"] == "reconfigure_successful"
    # Our strings.json wording, not the homeassistant domain's (HA 2026.10+).
    assert "translation_domain" not in result
    assert entry.data["api_key"] == "proxy-token"


async def test_reconfigure_to_other_server_drops_api_key(
    hass: HomeAssistant, fake
) -> None:
    """The stored key is never sent to a different host or port."""
    _, url = fake
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": url, "api_key": "proxy-token"}
    )
    entry = result["result"]
    await hass.async_block_till_done()
    # A second server on the same host, but another port.
    server = FakeAudioCpp()
    test_server = TestServer(server.app, host="127.0.0.1")
    await test_server.start_server()
    other = str(test_server.make_url("/"))

    server.api_key = "proxy-token"
    server.auth_headers.clear()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": other}
    )
    assert result["errors"] == {"base": "api_key_for_new_server"}
    assert server.auth_headers == [None]
    # A wrong key typed in is a plain auth error.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": other, "api_key": "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": other, "api_key": "proxy-token"}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {"url": normalize_url(other), "api_key": "proxy-token"}
    await hass.async_block_till_done()

    # A server that needs no key: the blank field stores none.
    server.api_key = None
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": url}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {"url": normalize_url(url)}
    await hass.async_block_till_done()
    await test_server.close()


async def test_reauth(hass: HomeAssistant, fake) -> None:
    """A rejected key at setup starts reauth; a new valid key reloads the entry."""
    server, url = fake
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": url, "api_key": "old-token"}
    )
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # The proxy now wants another key: setup fails with an auth error.
    server.api_key = "new-token"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = entry.async_get_active_flows(hass, {"reauth"})
    flow = next(flows)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert result["step_id"] == "reauth_confirm"
    assert "old-token" not in str(result)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_key": "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_key": "new-token"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert "translation_domain" not in result
    assert entry.data == {"url": normalize_url(url), "api_key": "new-token"}
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # Started by hand on a loaded entry, the update listener does the reload.
    server.api_key = "third-token"
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    flow = next(entry.async_get_active_flows(hass, {"reauth"}))
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "third-token"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["api_key"] == "third-token"
    assert entry.state is ConfigEntryState.LOADED


async def test_streaming_tts(hass: HomeAssistant, fake) -> None:
    """Test streaming text-to-speech."""
    server, url = fake
    entry = await _add_server(hass, url)
    result = await _add_engine(
        hass,
        entry,
        "tts",
        "kitt-en",
        {
            "name": "KITT English",
            "languages": ["en"],
            "voice": "kitt_eng",
            "streaming": True,
            "split_sentences": True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    sub = _subentry(entry, "tts")
    # The probe found the rate the stream itself never reports.
    assert sub.data["sample_rate"] == SAMPLE_RATE and sub.data["channels"] == 1

    entity = _entity(hass, tts.DATA_COMPONENT, "tts", sub.subentry_id)
    assert entity.async_supports_streaming_input()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [v.voice_id for v in entity.async_get_supported_voices("en")] == [
        "kitt_eng",
        "alba",
    ]

    server.speech_requests.clear()
    first = "Good evening, Michael. "
    second = "I am scanning the area now."
    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(
            language="en",
            options={},
            message_gen=_text(
                "Good eve", "ning, Michael. I am scan", "ning the area now."
            ),
        )
    )
    assert response.extension == "wav"
    audio = await _collect(response)
    with wave.open(io.BytesIO(audio), "rb") as reader:
        assert reader.getframerate() == SAMPLE_RATE
    assert audio[44:] == _expected_pcm(first.strip()) + _expected_pcm(second)
    # One SSE request per sentence, voice sent, model's format fields forced.
    assert [r["input"] for r in server.speech_requests] == [first.strip(), second]
    assert all(
        r["stream_format"] == "sse"
        and r["response_format"] == "pcm"
        and r["voice"] == "kitt_eng"
        for r in server.speech_requests
    )

    # An SSE error event surfaces as a Home Assistant error.
    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(
            language="en", options={}, message_gen=_text("Please FAIL now.")
        )
    )
    with pytest.raises(HomeAssistantError, match="boom"):
        await _collect(response)

    # The non-streaming entry point returns a complete, correctly sized WAV.
    _extension, data = await entity.async_get_tts_audio(
        "Short test sentence here.", "en", {}
    )
    with wave.open(io.BytesIO(data), "rb") as reader:
        assert reader.getnframes() == len("Short test sentence here.")


async def test_streaming_probe(hass: HomeAssistant, fake) -> None:
    """Test that saving a streaming engine also checks the streaming endpoint."""
    server, url = fake
    entry = await _add_server(hass, url)
    server.stream_error = "output gain does not support streaming"
    settings = {
        "name": "KITT",
        "languages": ["en"],
        "streaming": True,
        "split_sentences": True,
    }

    # The plain request works, the streaming one is refused: not saved.
    result = await _add_engine(hass, entry, "tts", "kitt-en", settings)
    assert result["errors"] == {"base": "probe_failed"}
    error = result["description_placeholders"]["error"]
    assert error.startswith("Streaming: ") and "output gain" in error
    assert [("stream_format" in r) for r in server.speech_requests] == [False, True]

    # Once streaming works, the same form saves.
    server.stream_error = None
    server.speech_requests.clear()
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    assert [("stream_format" in r) for r in server.speech_requests] == [False, True]

    # With streaming off, only the plain request is made.
    server.stream_error = "output gain does not support streaming"
    server.speech_requests.clear()
    result = await _add_engine(
        hass, entry, "tts", "kitt-en", {**settings, "streaming": False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    assert [("stream_format" in r) for r in server.speech_requests] == [False]


async def test_voices_load_in_background(hass: HomeAssistant, fake) -> None:
    """A slow voice listing does not hold up setup; a failed one lists no voices."""
    server, url = fake
    entry = await _add_server(hass, url)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tts"), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"model": "kokoro"}
    )
    # Hold the listing only from here on: the settings form has its own.
    server.voices_gate = asyncio.Event()
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Kokoro", "languages": ["en"], "voice": "alba"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entity = _entity(
        hass, tts.DATA_COMPONENT, "tts", _subentry(entry, "tts").subentry_id
    )
    # The engine is up while the listing is still pending, and still takes a voice.
    assert hass.states.get(entity.entity_id) is not None
    assert entity.async_get_supported_voices("en") is None
    assert entity.supported_options == ["voice"]
    assert entity.default_options == {"voice": "alba"}

    server.voices_gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [v.voice_id for v in entity.async_get_supported_voices("en")] == [
        "kitt_eng",
        "alba",
    ]

    # After a failed listing (here on reload) there are simply no voices.
    server.voices_fail = True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    entity = _entity(
        hass, tts.DATA_COMPONENT, "tts", _subentry(entry, "tts").subentry_id
    )
    assert entity.async_get_supported_voices("en") is None
    extension, _data = await entity.async_get_tts_audio(
        "Hello there, voice test.", "en", {}
    )
    assert extension == "wav" and server.speech_requests[-1]["voice"] == "alba"


async def test_stream_closed_when_reader_stops(hass: HomeAssistant, fake) -> None:
    """Stopping early closes the server stream at once, not on garbage collection."""
    _, url = fake
    entry = await _add_server(hass, url)
    await _add_engine(
        hass,
        entry,
        "tts",
        "kitt-en",
        {
            "name": "KITT English",
            "languages": ["en"],
            "streaming": True,
            "split_sentences": False,
        },
    )
    entity = _entity(
        hass, tts.DATA_COMPONENT, "tts", _subentry(entry, "tts").subentry_id
    )
    closed = []

    async def synthesize_stream(model, text, **kwargs):
        try:
            yield b"\x01\x00"
            yield b"\x02\x00"
        finally:
            closed.append(True)

    entity.client = type(
        "Client", (), {"synthesize_stream": staticmethod(synthesize_stream)}
    )()
    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(
            language="en", options={}, message_gen=_text("Some text to say.")
        )
    )
    data_gen = response.data_gen
    await anext(data_gen)  # WAV header
    await anext(data_gen)  # first PCM chunk
    await data_gen.aclose()
    assert closed == [True]


async def test_offline_tts_and_probe_error(hass: HomeAssistant, fake) -> None:
    """Test text-to-speech while the server is offline, and probe errors."""
    server, url = fake
    # A server before v0.9.1 does not say which models take speed, so the
    # field is offered and the test synthesis decides.
    server.params = None
    entry = await _add_server(hass, url)

    # Speed is rejected by kitt-en: the test synthesis shows the server's reason.
    result = await _add_engine(
        hass,
        entry,
        "tts",
        "kitt-en",
        {
            "name": "x",
            "languages": ["en"],
            "streaming": False,
            "split_sentences": True,
            "speed": 1.5,
        },
    )
    assert result["errors"] == {"base": "probe_failed"}
    assert "does not support speed" in result["description_placeholders"]["error"]

    result = await _add_engine(
        hass,
        entry,
        "tts",
        "kokoro",
        {
            "name": "Kokoro",
            "languages": ["it-IT", "en"],
            "split_sentences": False,
            "extra_options": {"seed": 7, "model": "hijack"},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    sub = _subentry(entry, "tts")
    assert sub.data["streaming"] is False  # offline model: never streams
    entity = _entity(hass, tts.DATA_COMPONENT, "tts", sub.subentry_id)
    assert entity.default_language == "it-IT"

    server.speech_requests.clear()
    text = "Buonasera. Sono KITT, come posso aiutarti?"
    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(
            language="it-IT",
            options={"voice": "alba"},
            message_gen=_text("Buonasera. ", "Sono KITT, come posso aiutarti?"),
        )
    )
    audio = await _collect(response)
    assert audio[44:] == _expected_pcm(text)
    (request,) = server.speech_requests
    assert (
        request["model"] == "kokoro"
        and request["seed"] == 7
        and request["voice"] == "alba"
    )
    assert "stream_format" not in request


async def _tts_entity(hass, entry, model: str, settings: dict):
    result = await _add_engine(hass, entry, "tts", model, settings)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done(wait_background_tasks=True)
    return _entity(hass, tts.DATA_COMPONENT, "tts", _subentry(entry, "tts").subentry_id)


async def _store_call_options(hass, entry, names: list[str]):
    """Store an allow-list the form would refuse, reload, return the new entity."""
    subentry = _subentry(entry, "tts")
    hass.config_entries.async_update_subentry(
        entry, subentry, data={**subentry.data, "call_options": names}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return _entity(hass, tts.DATA_COMPONENT, "tts", subentry.subentry_id)


async def _speak(entity, **options) -> bytes:
    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(
            language="en", options=options, message_gen=_text("Hello there.")
        )
    )
    return await _collect(response)


async def test_call_options_field(hass: HomeAssistant, fake) -> None:
    """The settings offer the model's plain options; nothing is allowed by default."""
    _server, url = fake
    entry = await _add_server(hass, url)
    schema = await _settings_schema(hass, entry, "tts", "kokoro")
    fields = {str(key): value for key, value in schema.items()}
    selector = fields["call_options"]
    assert selector.config["multiple"] is True
    # Not the path option, not the speed the engine manages. The string file
    # option is offered (its type does not say), with its description.
    assert [(o["value"], o["label"]) for o in selector.config["options"]] == [
        ("seed", "seed"),
        ("voice_samples", "voice_samples: Comma-separated reference WAV paths"),
    ]

    entity = await _tts_entity(
        hass,
        entry,
        "kokoro",
        {"name": "Kokoro", "languages": ["en"], "split_sentences": False},
    )
    assert entity.supported_options == ["voice"]
    assert "call_options" not in _subentry(entry, "tts").data


async def test_call_options_follow_allow_list(hass: HomeAssistant, fake) -> None:
    """A call may set only the allowed options the model declares."""
    server, url = fake
    entry = await _add_server(hass, url)
    entity = await _tts_entity(
        hass,
        entry,
        "kokoro",
        {
            "name": "Kokoro",
            "languages": ["en"],
            "split_sentences": False,
            "call_options": ["seed"],
            "extra_options": {"options": {"seed": 7}},
        },
    )
    assert entity.supported_options == ["voice", "seed"]

    # HA passes strings from a script: they are converted by declared type, the
    # call wins over the engine's seed, and options not allowed are dropped.
    server.speech_requests.clear()
    await _speak(entity, seed="9", voice_samples="/etc/passwd")
    (request,) = server.speech_requests
    assert request["options"] == {"seed": 9}
    server.speech_requests.clear()
    await _speak(entity, seed="")
    assert server.speech_requests[0]["options"] == {"seed": 7}


async def test_call_options_override_engine_instruction(
    hass: HomeAssistant, fake
) -> None:
    """The engine's instruction is the default; a call's value replaces it once."""
    server, url = fake
    entry = await _add_server(hass, url)
    entity = await _tts_entity(
        hass,
        entry,
        "kitt-en",
        {
            "name": "KITT",
            "languages": ["en"],
            "split_sentences": False,
            "instruction": "a calm, low voice",
            "call_options": ["instruct"],
            "extra_options": {"options": {"seed": 3}},
        },
    )
    server.speech_requests.clear()
    await _speak(entity, instruct="cheerful and quick")
    await _speak(entity)
    assert [r["options"] for r in server.speech_requests] == [
        {"seed": 3, "instruct": "cheerful and quick"},
        {"seed": 3, "instruct": "a calm, low voice"},
    ]


async def test_call_options_through_tts_manager(hass: HomeAssistant, fake) -> None:
    """Home Assistant's own option check, as tts.speak runs it, follows the list.

    The manager refuses any option not in supported_options before the engine
    is called ("Unsupported options" from 2026.11, "Invalid options found"
    before).
    """
    _server, url = fake
    entry = await _add_server(hass, url)
    entity = await _tts_entity(
        hass,
        entry,
        "kokoro",
        {
            "name": "Kokoro",
            "languages": ["en"],
            "split_sentences": False,
            "call_options": ["seed"],
        },
    )
    # The form only offers plain options, but a stored list is filtered too:
    # a path option and a managed one are never accepted.
    entity = await _store_call_options(hass, entry, ["seed", "source_audio", "speed"])
    assert entity.supported_options == ["voice", "seed"]
    tts.async_create_stream(
        hass, entity.entity_id, language="en", options={"seed": "9"}
    )
    for refused in ("voice_samples", "source_audio", "speed", "instruct"):
        with pytest.raises(HomeAssistantError, match=refused):
            tts.async_create_stream(
                hass, entity.entity_id, language="en", options={refused: "x"}
            )


async def test_call_options_types_and_errors(hass: HomeAssistant, fake) -> None:
    """Call values are converted by the declared type and checked."""
    server, url = fake
    entry = await _add_server(hass, url)
    entity = await _tts_entity(
        hass,
        entry,
        "kitt-en",
        {
            "name": "KITT",
            "languages": ["en"],
            "voice": "kitt_eng",
            "streaming": True,
            "call_options": [
                "seed",
                "temperature",
                "text_chunk_mode",
                "do_sample",
                "instruct",
            ],
        },
    )
    server.speech_requests.clear()
    await _speak(
        entity,
        temperature="0.5",
        text_chunk_mode="tag_aware",
        do_sample="false",
        instruct="excited",
        preferred_format="wav",
    )
    (request,) = server.speech_requests
    assert request["options"] == {
        "temperature": 0.5,
        "text_chunk_mode": "tag_aware",
        "do_sample": False,
        "instruct": "excited",
    }

    for options, message in [
        ({"seed": "abc"}, "`seed` must be a whole number"),
        ({"seed": -1}, "`seed` must be at least 0"),
        ({"temperature": "warm"}, "`temperature` must be a number"),
        (
            {"text_chunk_mode": "bogus"},
            "`text_chunk_mode` must be one of word_budget, tag_aware",
        ),
        ({"do_sample": "maybe"}, "`do_sample` must be true or false"),
    ]:
        server.speech_requests.clear()
        with pytest.raises(ServiceValidationError, match=message):
            await _speak(entity, **options)
        assert not server.speech_requests  # refused before anything is sent


async def test_call_options_old_server(hass: HomeAssistant, fake) -> None:
    """A server without declared options accepts only the voice."""
    server, url = fake
    server.params = None  # before audio.cpp v0.9.1: no declared options
    entry = await _add_server(hass, url)
    entity = await _tts_entity(
        hass,
        entry,
        "kokoro",
        {"name": "Kokoro", "languages": ["en"], "split_sentences": False},
    )
    # Such a server offers no field; even an allowed option is not accepted.
    entity = await _store_call_options(hass, entry, ["seed"])
    assert entity.supported_options == ["voice"]
    await _speak(entity, voice="alba")
    assert server.speech_requests[-1]["voice"] == "alba"


async def test_speed_field_follows_model(hass: HomeAssistant, fake) -> None:
    """Test that the speed field is shown only for models that support it."""
    server, url = fake
    entry = await _add_server(hass, url)

    async def settings_fields(model: str) -> dict:
        schema = await _settings_schema(hass, entry, "tts", model)
        return {str(key): value for key, value in schema.items()}

    def bounds(selector) -> tuple:
        return selector.config["min"], selector.config["max"]

    # Pocket TTS declares no speed control, so there is no field to get wrong.
    assert "speed" not in await settings_fields("kitt-en")
    # Kokoro declares its range; a clone model declaring speed gets the field too.
    assert bounds((await settings_fields("kokoro"))["speed"]) == (0.5, 2.0)
    assert bounds((await settings_fields("chatterbox-italian"))["speed"]) == (0.25, 4.0)
    # A server before v0.9.1 does not say: the field is offered, the probe decides.
    server.params = None
    assert bounds((await settings_fields("kitt-en"))["speed"]) == (0.25, 4.0)


async def test_extra_options_checked(hass: HomeAssistant, fake) -> None:
    """Test that extra options are validated."""
    server, url = fake
    entry = await _add_server(hass, url)
    server.speech_requests.clear()
    settings = {
        "name": "KITT",
        "languages": ["en"],
        "streaming": True,
        "split_sentences": True,
        "extra_options": {
            "seed": 3,
            "language": "en",
            "model": "ignored",
            "max_tokens": 96,
            "text_chunk_tokens": 40,
            "temprature": 0.5,
            "options": {"text_chunk_mode": "endline", "sed": 1, "temperature": -1},
        },
    }
    result = await _add_engine(hass, entry, "tts", "kitt-en", settings)
    assert result["errors"] == {"base": "unknown_options"}
    error = result["description_placeholders"]["error"]
    assert "`max_tokens` is not an option of kitt-en" in error
    assert "`text_chunk_tokens` is a model option: put it inside `options`" in error
    assert (
        "`temprature` is neither a speech request field nor an option of kitt-en; "
        "did you mean `temperature`?"
    ) in error
    assert "`text_chunk_mode` must be one of word_budget, tag_aware" in error
    assert "`sed` is not an option of kitt-en; did you mean `seed`?" in error
    assert "`temperature` must be at least 0" in error
    # Declared, server-read and client-set fields pass.
    assert (
        "`seed` is" not in error
        and "`language`" not in error
        and "`model`" not in error
    )
    # Flagged before the test synthesis, so the server was not asked.
    assert server.speech_requests == []

    # Saving again unchanged keeps them: the model may take undeclared options.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result


def _suggested(result) -> dict:
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


async def test_cleared_fields_stay_cleared_after_error(
    hass: HomeAssistant, fake
) -> None:
    """Test that cleared fields stay cleared after a form error."""
    _server, url = fake
    entry = await _add_server(hass, url)
    # An STT prompt the user clears.
    settings = {
        "name": "Parakeet",
        "languages": ["not a tag"],
        "language_hint": "none",
        "prompt": "KITT",
    }
    result = await _add_engine(hass, entry, "stt", "parakeet", settings)
    assert result["errors"] == {"languages": "invalid_languages"}
    settings.pop("prompt")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    assert result["errors"] == {"languages": "invalid_languages"}
    assert "prompt" not in _suggested(result)

    # TTS voice, speed and extra options the user clears.
    settings = {
        "name": "Kokoro",
        "languages": ["not a tag"],
        "split_sentences": True,
        "voice": "alba",
        "speed": 1.5,
        "extra_options": {"seed": 7},
    }
    result = await _add_engine(hass, entry, "tts", "kokoro", settings)
    assert result["errors"] == {"languages": "invalid_languages"}
    assert _suggested(result)["extra_options"] == {"seed": 7}

    # The user clears the optional fields, but the languages are still wrong.
    for key in ("voice", "speed", "extra_options"):
        settings.pop(key)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    assert result["errors"] == {"languages": "invalid_languages"}
    suggested = _suggested(result)
    assert not {"voice", "speed", "extra_options"} & suggested.keys(), suggested

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**settings, "languages": ["en"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    data = _subentry(entry, "tts").data
    assert not {"voice", "speed", "extra_options"} & data.keys(), data


async def test_top_level_instruct(hass: HomeAssistant, fake) -> None:
    """Test sending the instruction as a top-level instruct."""
    server, url = fake
    entry = await _add_server(hass, url)
    settings = {
        "name": "KITT",
        "languages": ["en"],
        "streaming": True,
        "split_sentences": True,
        "extra_options": {"instruct": "calm", "instructions": "calm"},
    }
    # Newer servers read a top-level `instruct` and reject both spellings.
    result = await _add_engine(hass, entry, "tts", "kitt-en", settings)
    assert result["errors"] == {"base": "unknown_options"}
    error = result["description_placeholders"]["error"]
    assert "`instruct` and `instructions` cannot both be set" in error
    assert "`instruct` is a model option" not in error

    settings["extra_options"] = {"instruct": "calm"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    assert server.speech_requests[-1]["instruct"] == "calm"

    # Older servers ignore it at the top level.
    server.instruct_field = False
    result = await _add_engine(hass, entry, "tts", "kitt-en", settings)
    assert result["errors"] == {"base": "unknown_options"}
    assert (
        "`instruct` is a model option: put it inside `options`"
        in result["description_placeholders"]["error"]
    )


async def test_instruction_field(hass: HomeAssistant, fake) -> None:
    """Test the instruction field for models that declare an instruction."""
    server, url = fake
    entry = await _add_server(hass, url)

    async def settings_fields(model: str) -> set[str]:
        return {str(key) for key in await _settings_schema(hass, entry, "tts", model)}

    # Pocket TTS declares `instruct` here; Kokoro declares nothing like it.
    assert "instruction" in await settings_fields("kitt-en")
    assert "instruction" not in await settings_fields("kokoro")

    result = await _add_engine(
        hass,
        entry,
        "tts",
        "kitt-en",
        {
            "name": "KITT",
            "languages": ["en"],
            "split_sentences": True,
            "instruction": "a calm, low voice",
            "extra_options": {"options": {"seed": 3}},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    sub = _subentry(entry, "tts")
    assert sub.data["instruction_option"] == "instruct"
    assert sub.data["extra_options"] == {"options": {"seed": 3}}
    # The probe and every request carry it among the model's options.
    expected = {"seed": 3, "instruct": "a calm, low voice"}
    assert server.speech_requests[-1]["options"] == expected
    entity = _entity(hass, tts.DATA_COMPONENT, "tts", sub.subentry_id)
    await entity.async_get_tts_audio("Hi there.", "en", {})
    assert server.speech_requests[-1]["options"] == expected

    # A server that no longer describes options (before v0.9.1): the stored
    # option name keeps the field, also when the form comes back with an error.
    server.params = None
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tts"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"model": "kitt-en"}
    )
    settings = {
        "name": "KITT",
        "languages": ["en"],
        "split_sentences": True,
        "instruction": "a calm, low voice",
    }
    # kitt-en rejects speed, so the test synthesis fails.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**settings, "speed": 1.5}
    )
    assert result["errors"] == {"base": "probe_failed"}
    assert "instruction" in {str(key) for key in result["data_schema"].schema}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    assert result["type"] is FlowResultType.ABORT, result
    await hass.async_block_till_done()
    sub = _subentry(entry, "tts")
    assert sub.data["instruction"] == "a calm, low voice"
    assert sub.data["instruction_option"] == "instruct"


async def test_style_field(hass: HomeAssistant, fake) -> None:
    """Test VoxCPM2's style, written in parentheses before every text."""
    server, url = fake
    entry = await _add_server(hass, url)

    async def settings_fields(model: str) -> set[str]:
        return {str(key) for key in await _settings_schema(hass, entry, "tts", model)}

    assert "style" in await settings_fields("voxcpm2")
    assert "style" not in await settings_fields("kitt-en")

    settings = {
        "name": "KITT",
        "languages": ["en"],
        "streaming": True,
        "split_sentences": True,
    }
    # Blanks and the parentheses it is sent in are not part of the style.
    result = await _add_engine(
        hass, entry, "tts", "voxcpm2", {**settings, "style": " (calm, dry) "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    sub = _subentry(entry, "tts")
    assert sub.data["style"] == "calm, dry"
    # The test synthesis carries it, and so does every sentence of a reply.
    assert server.speech_requests[-1]["input"] == "(calm, dry)Hello."
    server.speech_requests.clear()
    entity = _entity(hass, tts.DATA_COMPONENT, "tts", sub.subentry_id)
    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(
            language="en",
            options={},
            message_gen=_text("Good evening, Stefano. ", "The lights are still on."),
        )
    )
    await _collect(response)
    assert [request["input"] for request in server.speech_requests] == [
        "(calm, dry)Good evening, Stefano.",
        "(calm, dry)The lights are still on.",
    ]
    server.speech_requests.clear()
    await entity.async_get_tts_audio("Good evening, Stefano.", "en", {})
    assert server.speech_requests[-1]["input"] == "(calm, dry)Good evening, Stefano."

    # Cleared on reconfigure: nothing is stored and the text goes as is.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tts"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"model": "voxcpm2"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**settings, "style": "()"}
    )
    assert result["type"] is FlowResultType.ABORT, result
    await hass.async_block_till_done()
    assert "style" not in _subentry(entry, "tts").data
    assert server.speech_requests[-1]["input"] == "Hello."


async def test_repair_issue_for_stale_options(hass: HomeAssistant, fake) -> None:
    """Test the repair issue for options the server no longer accepts."""
    server, url = fake
    entry = await _add_server(hass, url)
    result = await _add_engine(
        hass,
        entry,
        "tts",
        "kokoro",
        {
            "name": "Kokoro",
            "languages": ["en"],
            "split_sentences": True,
            "speed": 1.5,
            "extra_options": {"seed": 7},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    sub = _subentry(entry, "tts")
    issues = ir.async_get(hass)
    issue_id = f"engine_options_{entry.entry_id}_{sub.subentry_id}"
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    async def reload() -> None:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    # A server upgrade renames seed and drops speed control.
    server.params["kokoro"] = [{"name": "random_seed", "type": "int"}]
    await reload()
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_key == "engine_options"
    assert issue.config_entry_id == entry.entry_id
    assert issue.config_subentry_id == sub.subentry_id
    assert issue.translation_placeholders["engine"] == "Kokoro"
    assert issue.translation_placeholders["problems"] == (
        "kokoro has no speed control; `seed` is not an option of kokoro"
    )
    # The engine itself still loads.
    _entity(hass, tts.DATA_COMPONENT, "tts", sub.subentry_id)

    # Fixed on the server again: the issue goes away.
    server.params["kokoro"] = PARAMS["kokoro"]
    await reload()
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    # Removing the engine removes its issue.
    server.params["kokoro"] = []
    await reload()
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    hass.config_entries.async_remove_subentry(entry, sub.subentry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_repair_issue_removed_with_entry(hass: HomeAssistant, fake) -> None:
    """Test that Home Assistant removes the engines' issues with the server."""
    server, url = fake
    entry = await _add_server(hass, url)
    await _add_engine(
        hass,
        entry,
        "tts",
        "kokoro",
        {"name": "Kokoro", "languages": ["en"], "split_sentences": True, "speed": 1.5},
    )
    sub = _subentry(entry, "tts")
    server.params["kokoro"] = []
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    issue_id = f"engine_options_{entry.entry_id}_{sub.subentry_id}"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_busy_server_retries_later(
    hass: HomeAssistant, fake, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a longer setup retry while the server answers 503."""
    server, url = fake
    entry = await _add_server(hass, url)
    server.busy = True
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "Retrying in 60 seconds" in caplog.text


async def test_server_version_and_diagnostics(hass: HomeAssistant, fake) -> None:
    """Test the server build on the device page and in diagnostics."""
    _, url = fake
    entry = await _add_server(hass, url)
    await _add_engine(
        hass, entry, "stt", "parakeet", {"name": "Parakeet", "languages": ["en"]}
    )
    sub = _subentry(entry, "stt")
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, sub.subentry_id), entry.entry_id
    )
    assert device is not None and device.sw_version == "0.9.4 (1bbd8517)"

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["entry"]["url"] == "**REDACTED**"
    assert diagnostics["server_version"] == "0.9.4 (1bbd8517)"
    assert diagnostics["server"]["health"]["git_date"] == "2026-11-01"
    model = next(m for m in diagnostics["server"]["models"] if m["id"] == "parakeet")
    assert model["device"] == 0 and model["configured"] is True
    assert diagnostics["engines"] == [
        {"type": "stt", "title": "Parakeet", "data": dict(sub.data)}
    ]


async def test_diagnostics_error_hides_server(
    hass: HomeAssistant, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that a failed server call names neither the URL nor the host."""
    _, url = fake
    entry = await _add_server(hass, url)
    client = entry.runtime_data
    host = urlsplit(client.url).hostname
    assert host

    async def unreachable() -> dict:
        # The client's message, around aiohttp's, which names the host.
        raise AudioCppConnectionError(
            f"Error talking to audio.cpp at {client.url}: "
            f"Cannot connect to host {host}:1 ssl:default"
        )

    monkeypatch.setattr(client, "health", unreachable)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    error = diagnostics["server"]["error"]
    assert client.url not in error and host not in error
    assert error == (
        "Error talking to audio.cpp at **REDACTED**: "
        "Cannot connect to host **REDACTED**:1 ssl:default"
    )


async def test_diagnostics_not_loaded(hass: HomeAssistant, fake) -> None:
    """Test diagnostics of an entry waiting to retry, and redacted options."""
    server, url = fake
    entry = await _add_server(hass, url)
    result = await _add_engine(
        hass,
        entry,
        "tts",
        "kokoro",
        {
            "name": "Kokoro",
            "languages": ["en"],
            "split_sentences": True,
            "extra_options": {"seed": 7},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    server.busy = True
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY

    requests = len(server.auth_headers)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert len(server.auth_headers) == requests
    assert diagnostics["server"] == {"error": "not loaded"}
    assert diagnostics["server_version"] is None
    assert diagnostics["entry"]["url"] == "**REDACTED**"
    (engine,) = diagnostics["engines"]
    assert engine["data"]["model"] == "kokoro"
    assert engine["data"]["extra_options"] == "**REDACTED**"


async def test_stt_live_and_file(hass: HomeAssistant, fake) -> None:
    """Test live and file speech-to-text."""
    server, url = fake
    entry = await _add_server(hass, url)
    result = await _add_engine(
        hass,
        entry,
        "stt",
        "nemotron-stream",
        {
            "name": "Nemotron",
            "languages": ["en"],
            "streaming": True,
            "language_hint": "full",
            "prompt": "KITT, Michael",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    sub = _subentry(entry, "stt")
    entity = _entity(hass, stt.DATA_COMPONENT, "stt", sub.subentry_id)
    metadata = _metadata("en-US")

    async def mic() -> AsyncGenerator[bytes]:
        for _ in range(5):
            yield b"\x01\x00" * 160

    results = [
        result
        async for result in entity.internal_async_process_audio_stream_with_progress(
            metadata, mic()
        )
    ]
    # The transcript so far while the audio streams, then the final text.
    *partials, final = results
    assert final == stt.SpeechResult("live 1600 bytes", stt.SpeechResultState.SUCCESS)
    assert partials and all(isinstance(p, stt.PartialSpeechResult) for p in partials)
    texts = [p.text for p in partials]
    assert all(b.startswith(a) for a, b in itertools.pairwise(texts))
    # The fake's whitespace-only deltas repeat no partial.
    assert all(a != b for a, b in itertools.pairwise(texts))
    assert texts[-1].count("[") == len(texts)
    (live,) = server.live
    assert live["model"] == "nemotron-stream" and live["sample_rate"] == "16000"
    assert live["language"] == "en-US" and live["prompt"] == "KITT, Michael"
    assert live["chunked"] == "chunked"

    # The older final-result-only method, which some integrations call
    # directly instead of going through Home Assistant's entry points.
    result = await entity.async_process_audio_stream(metadata, mic())
    assert result == stt.SpeechResult("live 1600 bytes", stt.SpeechResultState.SUCCESS)
    assert len(server.live) == 2

    # Same model, file upload instead of live.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "stt"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"model": "parakeet"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Parakeet", "languages": ["en"], "language_hint": "code"},
    )
    assert (
        result["type"] is FlowResultType.ABORT
        and result["reason"] == "reconfigure_successful"
    )
    assert "translation_domain" not in result
    await hass.async_block_till_done()
    entity = _entity(hass, stt.DATA_COMPONENT, "stt", sub.subentry_id)
    result = await entity.internal_async_process_audio_stream(metadata, mic())
    assert result == stt.SpeechResult("heard 800 frames", stt.SpeechResultState.SUCCESS)
    (upload,) = server.transcriptions
    assert upload == {
        "model": "parakeet",
        "language": "en",
        "prompt": None,
        "filename": "audio.wav",
        "frames": 800,
        "rate": 16000,
    }


async def test_stt_end_of_speech(hass: HomeAssistant, fake, monkeypatch) -> None:
    """Test the server-side end of speech for a model that declares it."""
    server, url = fake
    entry = await _add_server(hass, url)
    assert "end_of_speech_ms" not in await _settings_schema(
        hass, entry, "stt", "nemotron-stream"
    )
    assert "end_of_speech_ms" in await _settings_schema(
        hass, entry, "stt", "gigaam-stream"
    )

    # Streaming off: the pause is dropped, Home Assistant keeps its own VAD.
    settings = {
        "name": "GigaAM",
        "languages": ["en"],
        "streaming": False,
        "language_hint": "none",
        "end_of_speech_ms": 600.0,
    }
    result = await _add_engine(hass, entry, "stt", "gigaam-stream", settings)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    sub = _subentry(entry, "stt")
    assert "end_of_speech_ms" not in sub.data
    entity = _entity(hass, stt.DATA_COMPONENT, "stt", sub.subentry_id)
    assert entity.audio_processing.requires_external_vad is True

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "stt"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"model": "gigaam-stream"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**settings, "streaming": True}
    )
    assert result["reason"] == "reconfigure_successful", result
    await hass.async_block_till_done()
    assert _subentry(entry, "stt").data["end_of_speech_ms"] == 600
    entity = _entity(hass, stt.DATA_COMPONENT, "stt", sub.subentry_id)
    assert entity.audio_processing.requires_external_vad is False

    metadata = _metadata("en")
    sent = 0

    async def mic() -> AsyncGenerator[bytes]:
        # A microphone that would keep going: the server's pause ends it.
        nonlocal sent
        for _ in range(200):
            sent += 1
            yield b"\x01\x00" * 160
            await asyncio.sleep(0.01)

    result = await entity.internal_async_process_audio_stream(metadata, mic())
    assert result.result is stt.SpeechResultState.SUCCESS
    assert result.text.startswith("details ")
    (live,) = server.live
    assert live["route"] == "details"
    assert live["chunking_strategy"] == (
        '{"type": "server_vad", "silence_duration_ms": 600}'
    )
    assert 3 <= sent < 200 and live["bytes"] < 200 * 320

    # A microphone that goes quiet without closing still gets its transcript.
    server.live.clear()

    async def quiet_mic() -> AsyncGenerator[bytes]:
        for _ in range(3):
            yield b"\x01\x00" * 160
            await asyncio.sleep(0.01)  # one network read per chunk
        await asyncio.Event().wait()

    async with asyncio.timeout(5):
        result = await entity.internal_async_process_audio_stream(metadata, quiet_mic())
    assert result.text == "details 960 bytes"

    # If the server never closes a segment, the length limit ends the command.
    server.live.clear()
    server.segment_after = None
    monkeypatch.setattr(api, "MAX_COMMAND_SECONDS", 0.05)  # 1600 bytes
    sent = 0
    result = await entity.internal_async_process_audio_stream(metadata, mic())
    assert result.text == "details 1600 bytes" and sent == 5


async def test_language_hint_suggested_for_nemotron_transcribe(
    hass: HomeAssistant, fake
) -> None:
    """Test that Nemotron Transcribe gets the language code by default."""
    _, url = fake
    entry = await _add_server(hass, url)

    async def hint_default(model: str) -> str:
        schema = await _settings_schema(hass, entry, "stt", model)
        return next(k for k in schema if k == "language_hint").default()

    assert await hint_default("nemotron-transcribe") == "code"
    assert await hint_default("parakeet") == "none"


async def test_languages_from_model_spec(hass: HomeAssistant, fake) -> None:
    """Test the language picker built from the model's spec (audio.cpp v0.9.9)."""
    server, url = fake
    entry = await _add_server(hass, url)

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tts"), context={"source": "user"}
    )
    labels = {
        o["value"]: o["label"]
        for o in result["data_schema"].schema["model"].config["options"]
    }
    assert labels["voxcpm2"] == "voxcpm2 (VoxCPM2, streaming)"
    assert labels["kokoro"] == "kokoro (kokoro_tts, offline)"

    async def languages(kind: str, model: str) -> tuple[list[str], list[str]]:
        schema = await _settings_schema(hass, entry, kind, model)
        key = next(k for k in schema if k == "languages")
        return key.default(), schema[key].config["options"]

    hass.config.language, hass.config.country = "en", "US"
    default, options = await languages("stt", "nemotron-stream")
    assert default == ["en-US"]
    assert options == ["en-US", "de-DE", "en-GB", "it-IT", "pt-BR"]
    # No tag for the country: every regional tag of the language.
    hass.config.country = "IT"
    assert (await languages("stt", "nemotron-stream"))[0] == ["en-GB", "en-US"]
    hass.config.language = "it"
    assert (await languages("stt", "nemotron-stream"))[0] == ["it-IT"]
    # A language the spec lists as is; entries that aren't tags are left out.
    default, options = await languages("tts", "voxcpm2")
    assert default == ["it"] and options == ["it", "zh", "en"]
    # A spec with no tags ("auto"), a model without a spec, an older server.
    common = (await languages("stt", "parakeet"))[1]
    assert common[0] == "it" and "en-US" in common
    assert await languages("stt", "nemotron-transcribe") == (["it"], common)
    server.specs = None
    assert await languages("stt", "nemotron-stream") == (["it"], common)
    hass.config.language = "pt"
    assert (await languages("stt", "nemotron-stream"))[0] == ["pt"]

    server.specs = copy.deepcopy(SPECS)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    model = next(m for m in diagnostics["server"]["models"] if m["id"] == "voxcpm2")
    assert model["display_name"] == "VoxCPM2"
    assert model["languages"] == ("zh", "zh dialects", "en", "it")


async def test_tts_through_home_assistant(hass: HomeAssistant, fake) -> None:
    """Go through Home Assistant's TTS manager, as tts.speak and Assist do.

    Calling the entity directly skips the manager's own checks; this caught an
    unnamed entity being refused with "TTS engine name is not set".
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is None:
        imageio_ffmpeg = pytest.importorskip(
            "imageio_ffmpeg", reason="needs an ffmpeg binary"
        )
        ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    assert await async_setup_component(
        hass, "ffmpeg", {"ffmpeg": {"ffmpeg_bin": ffmpeg_bin}}
    )

    _server, url = fake
    entry = await _add_server(hass, url)
    await _add_engine(
        hass,
        entry,
        "tts",
        "kitt-en",
        {
            "name": "omnivoice-eng",
            "languages": ["en"],
            "voice": "kitt_eng",
            "streaming": True,
            "split_sentences": True,
        },
    )
    # The harness shares one config dir between tests and runs. Without
    # this, the fake server's tiny clips stay in its TTS file cache and are
    # served to later runs that ask for the same message.
    hass.data[DATA_TTS_MANAGER].use_file_cache = False
    sub = _subentry(entry, "tts")
    entity_id = er.async_get(hass).async_get_entity_id("tts", DOMAIN, sub.subentry_id)
    assert entity_id == "tts.omnivoice_eng"
    assert hass.states.get(entity_id).name == "omnivoice-eng"

    # A whole message, as tts.speak sends it. By default the manager hands
    # players MP3.
    stream = tts.async_create_stream(hass, entity_id, language="en")
    stream.async_set_message("Good evening, Michael. I am monitoring the area.")
    audio = b"".join([chunk async for chunk in stream.async_stream_result()])
    assert stream.extension == "mp3" and len(audio) > 0

    # Asking for WAV keeps the samples exact, so the content can be checked.
    stream = tts.async_create_stream(
        hass, entity_id, language="en", options={"preferred_format": "wav"}
    )
    stream.async_set_message("Good evening, Michael. I am monitoring the area.")
    audio = b"".join([chunk async for chunk in stream.async_stream_result()])
    assert stream.extension == "wav"
    assert _frames(audio) == _expected_pcm("Good evening, Michael.") + _expected_pcm(
        "I am monitoring the area."
    )

    # A streamed message, as Assist sends an LLM reply.
    stream = tts.async_create_stream(
        hass, entity_id, language="en", options={"preferred_format": "wav"}
    )
    stream.async_set_message_stream(
        _text("All qu", "iet tonight, Michael. ", "Shall I continue?")
    )
    audio = b"".join([chunk async for chunk in stream.async_stream_result()])
    assert _frames(audio) == _expected_pcm(
        "All quiet tonight, Michael."
    ) + _expected_pcm("Shall I continue?")
