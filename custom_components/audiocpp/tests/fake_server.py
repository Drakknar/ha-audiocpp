"""A stand-in audio.cpp server speaking the documented wire format."""

import asyncio
import base64
import copy
import io
import json
import wave

from aiohttp import web

SAMPLE_RATE = 24000
MODELS = [
    {"id": "kitt-en", "family": "pocket_tts", "task": "tts", "mode": "streaming"},
    {"id": "kokoro", "family": "kokoro_tts", "task": "tts", "mode": "offline"},
    {
        "id": "chatterbox-italian",
        "family": "chatterbox",
        "task": "clon",
        "mode": "offline",
    },
    {"id": "voxcpm2", "family": "voxcpm2", "task": "tts", "mode": "streaming"},
    {
        "id": "nemotron-stream",
        "family": "nemotron_asr",
        "task": "asr",
        "mode": "streaming",
    },
    {"id": "parakeet", "family": "parakeet_tdt", "task": "asr", "mode": "offline"},
    {
        "id": "nemotron-transcribe",
        "family": "nemotron_transcribe",
        "task": "asr",
        "mode": "offline",
    },
    {"id": "gigaam-stream", "family": "gigaam_asr", "task": "asr", "mode": "streaming"},
]
# Request options each model declares (``include_params``, audio.cpp v0.9.1+).
PARAMS = {
    "kitt-en": [
        {"name": "seed", "type": "int", "min": 0},
        {"name": "temperature", "type": "float", "default": 0.7, "min": 0},
        {"name": "text_chunk_tokens", "type": "int", "min": 1},
        {
            "name": "text_chunk_mode",
            "type": "enum",
            "preset": "text_chunk_mode_full",
            "values": ["word_budget", "tag_aware"],
        },
        {"name": "instruct", "type": "string"},
        {"name": "do_sample", "type": "bool"},
    ],
    "kokoro": [
        {"name": "seed", "type": "int", "min": 0},
        {"name": "source_audio", "type": "audio_path"},
        # A file option declared as plain text, as moss_ttsd and vibevoice do.
        {
            "name": "voice_samples",
            "type": "string",
            "description": "Comma-separated reference WAV paths",
        },
        {"name": "speed", "type": "float", "default": 1, "min": 0.5, "max": 2.0},
    ],
    "chatterbox-italian": [
        {"name": "language", "type": "string"},
        {"name": "exaggeration", "type": "float", "default": 0.5},
        {"name": "speed", "type": "float", "default": 1},
    ],
    # Declares no instruction: its style goes in parentheses before the text.
    "voxcpm2": [
        {"name": "retry_badcase", "type": "bool", "default": True},
        {"name": "seed", "type": "int", "default": 1234},
    ],
    "nemotron-stream": [],
    "parakeet": [],
    "nemotron-transcribe": [{"name": "language", "type": "string"}],
    "gigaam-stream": [
        {"name": "return_timestamps", "type": "bool"},
        {"name": "endpoint_silence_ms", "type": "int", "min": 0},
    ],
}
# Parts of each model's resolved spec (``include_spec``, audio.cpp v0.9.9+), as
# the real specs write them; a model without one gets no ``spec``.
SPECS = {
    "voxcpm2": {
        "family": "voxcpm2",
        "display_name": "VoxCPM2",
        "description": "OpenBMB tokenizer-free TTS model.",
        "tasks": ["tts", "clone", "design"],
        "languages": ["zh", "zh dialects", "en", "it"],
    },
    "nemotron-stream": {
        "family": "nemotron_asr",
        "display_name": "Nemotron 3.5 ASR",
        "languages": ["de-DE", "en-GB", "en-US", "it-IT", "pt-BR"],
    },
    "nemotron-transcribe": {
        "display_name": "Nemotron Transcribe",
        "languages": ["auto"],
    },
}


def _pcm(text: str) -> bytes:
    # One 16-bit sample per character, value = character code, so a test can
    # read back which text produced which audio.
    return b"".join(
        min(ord(ch), 32767).to_bytes(2, "little", signed=True) for ch in text
    )


def _wav(pcm: bytes) -> bytes:
    with io.BytesIO() as buffer:
        with wave.open(buffer, "wb") as writer:
            writer.setframerate(SAMPLE_RATE)
            writer.setsampwidth(2)
            writer.setnchannels(1)
            writer.writeframes(pcm)
        return buffer.getvalue()


def _error(status: int, message: str) -> web.Response:
    return web.json_response(
        {"error": {"message": message, "type": "invalid_request_error"}}, status=status
    )


class FakeAudioCpp:
    """Records what it was sent so tests can assert on it."""

    def __init__(self) -> None:
        """Start with no requests recorded and the current server's params."""
        self.speech_requests: list[dict] = []
        self.transcriptions: list[dict] = []
        self.live: list[dict] = []
        # None acts as a server before v0.9.1, which reports no params.
        self.params: dict[str, list[dict]] | None = copy.deepcopy(PARAMS)
        # None acts as a server before v0.9.9, which sends no specs.
        self.specs: dict[str, dict] | None = copy.deepcopy(SPECS)
        # Set to hold /v1/audio/voices until the event is set.
        self.voices_gate: asyncio.Event | None = None
        self.voices_fail = False
        # Set to answer 401 unless this Bearer token is sent, like a proxy.
        self.api_key: str | None = None
        self.auth_headers: list[str | None] = []
        # False acts as a server before v0.9.2-drama3-base-small, which lists
        # no `device`/`configured` and ignores a top-level `instruct`.
        self.instruct_field = True
        # Set to make /health answer 503, as a server whose models are busy.
        self.busy = False
        # Set to refuse streaming speech only, as audio.cpp v0.9.8 does for
        # output gain or limiting.
        self.stream_error: str | None = None
        # Live details: the chunk after which a segment closes (None: never).
        self.segment_after: int | None = 3
        self.app = web.Application(middlewares=[self._auth])
        self.app.router.add_get("/health", self.health)
        self.app.router.add_get("/v1/models", self.models)
        self.app.router.add_get("/v1/audio/voices", self.voices)
        self.app.router.add_post("/v1/audio/speech", self.speech)
        self.app.router.add_post("/v1/audio/transcriptions", self.transcribe)
        self.app.router.add_post("/v1/audio/transcriptions/live", self.transcribe_live)
        self.app.router.add_post(
            "/v1/audio/transcriptions/live/details", self.transcribe_live
        )

    @web.middleware
    async def _auth(self, request: web.Request, handler):
        header = request.headers.get("Authorization")
        self.auth_headers.append(header)
        if self.api_key is not None and header != f"Bearer {self.api_key}":
            return _error(401, "unauthorized")
        return await handler(request)

    async def health(self, request: web.Request) -> web.Response:
        """Answer /health, with the build fields audio.cpp v0.9.3 added."""
        if self.busy:
            return _error(503, "server_busy")
        return web.json_response(
            {
                "status": "ok",
                "backend": "cpu",
                "models": len(MODELS),
                "version": "0.9.4",
                "git": "1bbd8517c0ffee",
                "git_date": "2026-11-01",
            }
        )

    async def models(self, request: web.Request) -> web.Response:
        """Answer /v1/models."""
        data = [{**m, "object": "model", "loaded": False} for m in MODELS]
        if self.instruct_field:
            for entry in data:
                entry.update(device=0, configured=True)
        if self.params is not None and request.query.get("include_params") == "true":
            for entry in data:
                entry["params"] = self.params[entry["id"]]
        if self.specs is not None and request.query.get("include_spec") == "true":
            for entry in data:
                if entry["id"] in self.specs:
                    entry["spec"] = self.specs[entry["id"]]
        return web.json_response({"object": "list", "data": data})

    async def voices(self, request: web.Request) -> web.Response:
        """Answer /v1/audio/voices, after the gate if set, or fail if told to."""
        if self.voices_gate is not None:
            await self.voices_gate.wait()
        if self.voices_fail:
            return _error(500, "voices unavailable")
        return web.json_response({"voices": ["kitt_eng", "alba"]})

    async def speech(self, request: web.Request) -> web.StreamResponse:
        """Record a speech request and return audio."""
        body = await request.json()
        self.speech_requests.append(body)
        model = next((m for m in MODELS if m["id"] == body["model"]), None)
        if model is None:
            return _error(400, f"unknown model: {body['model']}")
        if "speed" in body and body["model"] == "kitt-en":
            return _error(400, "model does not support speed")
        if self.instruct_field and "instruct" in body and "instructions" in body:
            return _error(400, "instruct and instructions cannot both be set")
        text = body["input"]
        if "stream_format" not in body:
            return web.Response(body=_wav(_pcm(text)), content_type="audio/wav")
        if model["mode"] != "streaming":
            return _error(
                500, "speech streaming requires a model configured with mode=streaming"
            )
        if self.stream_error is not None:
            return _error(400, self.stream_error)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if "FAIL" in text:
            await response.write(
                b'data: {"type":"error","error":{"message":"boom"}}\n\n'
            )
            await response.write_eof()
            return response
        pcm = _pcm(text)
        half = len(pcm) // 2 // 2 * 2
        for part in (pcm[:half], pcm[half:]):
            event = {
                "type": "speech.audio.delta",
                "audio": base64.b64encode(part).decode(),
            }
            await response.write(f"data: {json.dumps(event)}\n\n".encode())
        await response.write(
            b'data: {"type":"speech.audio.done","timing":{"ttft_ms":1}}\n\n'
        )
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response

    async def transcribe(self, request: web.Request) -> web.Response:
        """Record a transcription request and return its text."""
        form = await request.post()
        upload = form["file"]
        audio = upload.file.read()
        with wave.open(io.BytesIO(audio), "rb") as reader:
            frames = reader.getnframes()
            rate = reader.getframerate()
        self.transcriptions.append(
            {
                "model": form["model"],
                "language": form.get("language"),
                "prompt": form.get("prompt"),
                "filename": upload.filename,
                "frames": frames,
                "rate": rate,
            }
        )
        return web.json_response({"text": f" heard {frames} frames ", "timing": {}})

    async def transcribe_live(self, request: web.Request) -> web.StreamResponse:
        """Record a live transcription and stream its text.

        On the details route a "pause" after ``segment_after`` chunks closes a
        segment, as a model with a streaming VAD does (chunking_strategy). A
        speech_stopped before any text comes first, as for a cough.
        """
        details = request.path.endswith("/details")
        # Headers go out before the body is read, as the real server does, so
        # this only works if the client reads and writes at the same time.
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        received = 0
        chunks = 0
        async for chunk in request.content.iter_any():
            received += len(chunk)
            chunks += 1
            if details and chunks == 1:
                stopped = {"type": "input_audio_buffer.speech_stopped", "sample": 0}
                await response.write(f"data: {json.dumps(stopped)}\n\n".encode())
            delta = {"type": "transcript.text.delta", "delta": f"[{len(chunk)}]"}
            await response.write(f"data: {json.dumps(delta)}\n\n".encode())
            # A whitespace-only delta, which leaves the transcript unchanged.
            blank = {"type": "transcript.text.delta", "delta": " "}
            await response.write(f"data: {json.dumps(blank)}\n\n".encode())
            if details and chunks == self.segment_after:
                segment = {"type": "transcript.text.segment", "id": "seg_0"}
                await response.write(f"data: {json.dumps(segment)}\n\n".encode())
        self.live.append(
            {
                **request.query,
                "bytes": received,
                "chunked": request.headers.get("Transfer-Encoding"),
                "route": "details" if details else "live",
            }
        )
        prefix = "details" if details else "live"
        done = {"type": "transcript.text.done", "text": f"{prefix} {received} bytes"}
        await response.write(f"data: {json.dumps(done)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response
