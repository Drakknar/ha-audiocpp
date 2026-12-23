"""Config flow for the audio.cpp integration.

The main flow adds a server by URL. TTS and STT engines are config
subentries of that server: each picks a model from ``/v1/models`` and,
for a model the server runs in streaming mode, whether to use the
streaming endpoints.
"""

from collections.abc import Mapping
from contextlib import aclosing
import logging
import re
from typing import Any, override
from urllib.parse import urlsplit

import probatio

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import (
    CONF_API_KEY,
    CONF_MODEL,
    CONF_NAME,
    CONF_PROMPT,
    CONF_URL,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    AudioCppAuthError,
    AudioCppClient,
    AudioCppConnectionError,
    AudioCppError,
    ModelInfo,
    normalize_url,
    unix_socket_path,
)
from .const import (
    CONF_CALL_OPTIONS,
    CONF_CHANNELS,
    CONF_END_OF_SPEECH,
    CONF_EXTRA_OPTIONS,
    CONF_INSTRUCTION,
    CONF_INSTRUCTION_OPTION,
    CONF_LANGUAGE_HINT,
    CONF_LANGUAGES,
    CONF_SAMPLE_RATE,
    CONF_SPEED,
    CONF_SPLIT_SENTENCES,
    CONF_STREAMING,
    CONF_STYLE,
    CONF_VOICE,
    DOMAIN,
    LANGUAGE_HINT_CODE,
    LANGUAGE_HINT_NONE,
    LANGUAGE_HINTS,
    PROBE_TEXT,
    STYLE_FAMILIES,
    SUBENTRY_STT,
    SUBENTRY_TTS,
    TASK_ASR,
    TASK_CLONE,
    TASK_TTS,
)
from .options import (
    call_option_choices,
    check_speech_options,
    clean_style,
    speech_extra,
    styled,
)

_LOGGER = logging.getLogger(__name__)

# ASR families that take a language hint. Nemotron Transcribe maps a code such
# as en to the language name; builds before v0.9.4 pass a regional tag (en-US)
# through unmapped, so the code works on every build.
_LANGUAGE_HINT_FAMILIES = frozenset({"nemotron_transcribe"})
# Default bounds of the end-of-speech pause, in milliseconds.
END_OF_SPEECH_MIN = 100
END_OF_SPEECH_MAX = 5000

# Speed range offered when the model does not declare its own bounds.
SPEED_MIN = 0.25
SPEED_MAX = 4.0

# Offered in the language picker; any other tag can be typed in.
COMMON_LANGUAGES = [
    "en", "en-US", "en-GB", "it", "it-IT", "de", "de-DE", "fr", "fr-FR",
    "es", "es-ES", "pt", "pt-BR", "pt-PT", "nl", "nl-NL", "pl", "ru",
    "uk", "sv", "da", "nb", "fi", "cs", "el", "tr", "ar", "he", "hi",
    "ja", "ko", "zh", "zh-CN", "zh-TW",
]  # fmt: skip
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")

SERVER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        ),
        probatio.Optional(CONF_API_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


def _host_port(url: str) -> tuple[str | None, int | None]:
    """Return the host and port of a URL, with the scheme's default port.

    A Unix socket is its path, so a key is only kept for the same socket.
    """
    if (path := unix_socket_path(url)) is not None:
        return path, None
    parts = urlsplit(url)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return (parts.hostname or "").lower() or None, port


REAUTH_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_API_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


async def _validate_server(
    flow: ConfigFlow,
    user_input: dict[str, Any],
    current_key: str | None = None,
    current_url: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Check a server; return the data to store and any form errors.

    A blank API key keeps ``current_key``: the reconfigure form does not
    send the stored secret back to the browser to pre-fill it. The key is
    kept only while host and port stay those of ``current_url``, so it is
    never sent to a different server.
    """
    try:
        url = normalize_url(user_input[CONF_URL])
    except ValueError:
        return {}, {CONF_URL: "invalid_url"}
    data: dict[str, Any] = {CONF_URL: url}
    key_dropped = False
    if current_key and current_url and _host_port(url) != _host_port(current_url):
        key_dropped = True
        current_key = None
    if api_key := user_input.get(CONF_API_KEY) or current_key:
        data[CONF_API_KEY] = api_key
    client = AudioCppClient(async_get_clientsession(flow.hass), url, api_key)
    try:
        await client.health()
    except AudioCppAuthError:
        if key_dropped and not api_key:
            return data, {"base": "api_key_for_new_server"}
        return data, {"base": "invalid_auth"}
    except AudioCppConnectionError:
        return data, {"base": "cannot_connect"}
    except AudioCppError as err:
        _LOGGER.warning("audio.cpp server check failed: %s", err)
        return data, {"base": "not_audiocpp"}
    finally:
        await client.close()
    return data, {}


def _title(url: str) -> str:
    return f"audio.cpp ({urlsplit(url).netloc or url})"


class AudioCppConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add an audio.cpp server."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the server URL."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await _validate_server(self, user_input)
            if not errors:
                self._async_abort_entries_match({CONF_URL: data[CONF_URL]})
                return self.async_create_entry(
                    title=_title(data[CONF_URL]),
                    data=data,
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(SERVER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the server URL or proxy key."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await _validate_server(
                self, user_input, entry.data.get(CONF_API_KEY), entry.data[CONF_URL]
            )
            if not errors:
                if data[CONF_URL] != entry.data[CONF_URL]:
                    self._async_abort_entries_match({CONF_URL: data[CONF_URL]})
                # The entry's update listener reloads it. An explicit reason
                # keeps our own wording; since HA 2026.10 the default one is
                # translated by the homeassistant domain instead.
                return self.async_update_and_abort(
                    entry,
                    title=_title(data[CONF_URL]),
                    data=data,
                    reason="reconfigure_successful",
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                SERVER_SCHEMA, user_input or {CONF_URL: entry.data[CONF_URL]}
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start when the server (its proxy) rejects the stored API key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new API key and check it against the server."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await _validate_server(
                self,
                {
                    CONF_URL: entry.data[CONF_URL],
                    CONF_API_KEY: user_input[CONF_API_KEY],
                },
            )
            if not errors:
                # An explicit reason keeps our own wording (see reconfigure).
                if entry.update_listeners:
                    # Loaded: the update listener reloads it.
                    return self.async_update_and_abort(
                        entry, data=data, reason="reauth_successful"
                    )
                return self.async_update_reload_and_abort(
                    entry, data=data, reason="reauth_successful"
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            description_placeholders={"url": entry.data[CONF_URL]},
            errors=errors,
        )

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the engine types a server can host."""
        return {SUBENTRY_TTS: TTSSubentryFlow, SUBENTRY_STT: STTSubentryFlow}


class _EngineSubentryFlow(ConfigSubentryFlow):
    """Shared steps: pick a model, then engine settings."""

    _tasks: frozenset[str]

    def __init__(self) -> None:
        """Initialize the flow."""
        self._data: dict[str, Any] = {}
        self._models: dict[str, ModelInfo] = {}

    @property
    def _client(self) -> AudioCppClient:
        return self._get_entry().runtime_data

    @property
    def _model(self) -> ModelInfo | None:
        return self._models.get(self._data[CONF_MODEL])

    @property
    def _can_stream(self) -> bool:
        # A typed-in model the server did not list may still be streaming.
        model = self._model
        return model is None or model.streaming

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add an engine."""
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        return await self.async_step_model()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change an engine."""
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        subentry = self._get_reconfigure_subentry()
        self._data = {**subentry.data, CONF_NAME: subentry.title}
        return await self.async_step_model()

    async def async_step_model(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pick the model on the server."""
        errors: dict[str, str] = {}
        try:
            models = await self._client.models()
        except AudioCppError as err:
            _LOGGER.warning("Could not list audio.cpp models: %s", err)
            models = []
            errors["base"] = "cannot_list_models"
        self._models = {model.id: model for model in models}

        if user_input is not None:
            self._data[CONF_MODEL] = user_input[CONF_MODEL]
            return await self.async_step_settings()

        options = [
            SelectOptionDict(
                value=model.id,
                label=f"{model.id} ({model.display_name or model.family}, {model.mode})",
            )
            for model in models
            if model.task in self._tasks
        ]
        if not options and not errors:
            errors["base"] = "no_models"
        default = self._data.get(CONF_MODEL) or (
            options[0]["value"] if options else None
        )
        schema = probatio.Schema(
            {
                probatio.Required(CONF_MODEL, default=default)
                if default
                else probatio.Required(CONF_MODEL): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(step_id="model", data_schema=schema, errors=errors)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Override per engine type."""
        raise NotImplementedError

    def _spec_languages(self) -> list[str]:
        """Return the language tags the model's spec lists (audio.cpp v0.9.9+).

        Entries that are not a tag ("auto", "zh dialects") are left out.
        """
        model = self._model
        return [
            tag
            for tag in (model.languages if model else ())
            if _LANGUAGE_TAG.match(tag)
        ]

    def _default_languages(self, spec: list[str]) -> list[str]:
        """Return the languages a new engine starts with.

        Home Assistant's language, or the spec's tags for it when the spec
        only lists regional ones (Nemotron: en-US, en-GB for en): the tag for
        Home Assistant's country if there is one, otherwise all of them.
        """
        language = self.hass.config.language
        by_lower = {tag.lower(): tag for tag in spec}
        if not spec or language.lower() in by_lower:
            return [by_lower.get(language.lower(), language)]
        primary = language.split("-")[0].lower()
        if local := by_lower.get(f"{primary}-{self.hass.config.country or ''}".lower()):
            return [local]
        return [tag for tag in spec if tag.split("-")[0].lower() == primary] or [
            language
        ]

    def _language_field(self) -> dict[Any, Any]:
        spec = self._spec_languages()
        default = self._data.get(CONF_LANGUAGES) or self._default_languages(spec)
        options = list(dict.fromkeys([*default, *(spec or COMMON_LANGUAGES)]))
        return {
            probatio.Required(CONF_LANGUAGES, default=default): SelectSelector(
                SelectSelectorConfig(
                    options=options,
                    multiple=True,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        }

    @staticmethod
    def _check_languages(languages: list[str]) -> str | None:
        if not languages or not all(_LANGUAGE_TAG.match(tag) for tag in languages):
            return "invalid_languages"
        return None

    def _keep_input(self, user_input: dict[str, Any]) -> None:
        """Keep the submitted settings to show them again with an error.

        A cleared optional field (voice, speed, extra options, prompt) is
        missing from ``user_input``, so the earlier value must not be kept
        either: the form would offer it again and the next save store it.
        """
        self._data = {CONF_MODEL: self._data[CONF_MODEL], **user_input}

    def _finish(self, data: dict[str, Any]) -> SubentryFlowResult:
        title = data.pop(CONF_NAME)
        if self.source == "user":
            return self.async_create_entry(title=title, data=data)
        # An explicit reason keeps our own wording (see the server flow).
        return self.async_update_and_abort(
            self._get_entry(),
            self._get_reconfigure_subentry(),
            title=title,
            data=data,
            reason="reconfigure_successful",
        )


class TTSSubentryFlow(_EngineSubentryFlow):
    """Add or change a TTS engine."""

    _tasks = frozenset({TASK_TTS, TASK_CLONE})

    def __init__(self) -> None:
        """Initialize the flow."""
        super().__init__()
        # Settings last flagged by the option check. Submitting them again
        # unchanged keeps them: the server only describes its options, so a
        # model may still take one it does not declare.
        self._flagged: tuple[Any, Any] | None = None

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Voice, languages and streaming for a TTS engine."""
        errors: dict[str, str] = {}
        placeholders = {"model": self._data[CONF_MODEL], "error": ""}
        if user_input is not None:
            data = {CONF_MODEL: self._data[CONF_MODEL], **user_input}
            data.setdefault(CONF_STREAMING, False)
            if not self._can_stream:
                data[CONF_STREAMING] = False
            if data.get(CONF_INSTRUCTION) and (option := self._instruction_option):
                data[CONF_INSTRUCTION_OPTION] = option
            else:
                data.pop(CONF_INSTRUCTION, None)
            if self._takes_style and (style := clean_style(data.get(CONF_STYLE))):
                data[CONF_STYLE] = style
            else:
                data.pop(CONF_STYLE, None)
            if not data.get(CONF_CALL_OPTIONS):
                data.pop(CONF_CALL_OPTIONS, None)
            extra = data.get(CONF_EXTRA_OPTIONS)
            checked = (data.get(CONF_SPEED), extra)
            if error := self._check_languages(data[CONF_LANGUAGES]):
                errors[CONF_LANGUAGES] = error
            elif extra is not None and not isinstance(extra, dict):
                errors[CONF_EXTRA_OPTIONS] = "invalid_extra_options"
            elif checked != self._flagged and (problems := self._check_options(data)):
                self._flagged = checked
                errors["base"] = "unknown_options"
                placeholders["error"] = "; ".join(problems)
            else:
                error_text = await self._probe(data)
                if error_text is None:
                    return self._finish(data)
                errors["base"] = "probe_failed"
                placeholders["error"] = error_text
            self._keep_input(user_input)

        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                await self._settings_schema(), self._suggested()
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    def _suggested(self) -> dict[str, Any]:
        suggested = dict(self._data)
        model = self._model
        # VoxCPM2 streaming requires retry_badcase=false (server README). A
        # voice preset in server.json can set it instead (audio.cpp
        # v0.9.2-drama3-base-small and later), which this suggestion leaves
        # alone once extra options are cleared.
        if (
            CONF_EXTRA_OPTIONS not in suggested
            and model is not None
            and model.streaming
            and model.family == "voxcpm2"
        ):
            suggested[CONF_EXTRA_OPTIONS] = {"options": {"retry_badcase": False}}
        return suggested

    async def _settings_schema(self) -> probatio.Schema:
        try:
            voices = await self._client.voices(self._data[CONF_MODEL])
        except AudioCppError as err:
            _LOGGER.debug("Could not list voices: %s", err)
            voices = []
        fields: dict[Any, Any] = {
            probatio.Required(
                CONF_NAME, default=self._data.get(CONF_NAME, self._data[CONF_MODEL])
            ): TextSelector(),
            **self._language_field(),
            probatio.Optional(CONF_VOICE): SelectSelector(
                SelectSelectorConfig(
                    options=voices, custom_value=True, mode=SelectSelectorMode.DROPDOWN
                )
            ),
        }
        if self._can_stream:
            model = self._model
            fields[
                probatio.Required(
                    CONF_STREAMING,
                    default=self._data.get(
                        CONF_STREAMING, model is not None and model.streaming
                    ),
                )
            ] = BooleanSelector()
        fields[
            probatio.Required(
                CONF_SPLIT_SENTENCES, default=self._data.get(CONF_SPLIT_SENTENCES, True)
            )
        ] = BooleanSelector()
        if (speed_range := self._speed_range()) is not None:
            fields[probatio.Optional(CONF_SPEED)] = NumberSelector(
                NumberSelectorConfig(
                    min=speed_range[0],
                    max=speed_range[1],
                    step=0.05,
                    mode=NumberSelectorMode.BOX,
                )
            )
        if self._instruction_option is not None:
            fields[probatio.Optional(CONF_INSTRUCTION)] = TextSelector(
                TextSelectorConfig(multiline=True)
            )
        if self._takes_style:
            fields[probatio.Optional(CONF_STYLE)] = TextSelector()
        if choices := self._call_option_choices():
            fields[probatio.Optional(CONF_CALL_OPTIONS)] = SelectSelector(
                SelectSelectorConfig(
                    options=choices,
                    multiple=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        fields[probatio.Optional(CONF_EXTRA_OPTIONS)] = ObjectSelector()
        return probatio.Schema(fields)

    def _call_option_choices(self) -> list[SelectOptionDict]:
        """Return the options the owner may let ``tts.speak`` calls set.

        Only the model's plain-valued options (see ``call_option_choices``);
        none for a server that does not describe them.
        """
        model = self._model
        if model is None:
            return []
        return [
            SelectOptionDict(
                value=param.name,
                label=f"{param.name}: {param.description}"
                if param.description
                else param.name,
            )
            for param in call_option_choices(model)
        ]

    @property
    def _instruction_option(self) -> str | None:
        """Return the model's instruction option, or None to leave it out.

        Kept as stored for a model the server no longer lists (or a server
        that does not describe options), so a reconfigure keeps the text.
        """
        model = self._model
        if model is not None and model.params is not None:
            param = model.instruction_param
            return param.name if param is not None else None
        return self._data.get(CONF_INSTRUCTION_OPTION)

    @property
    def _takes_style(self) -> bool:
        """Return whether the model reads a style written before the text.

        Only VoxCPM2 does (its "controllable cloning"). A model the server no
        longer lists keeps the field while a style is stored, so a reconfigure
        does not silently drop it.
        """
        model = self._model
        if model is not None:
            return model.family in STYLE_FAMILIES
        return bool(self._data.get(CONF_STYLE))

    @override
    def _keep_input(self, user_input: dict[str, Any]) -> None:
        # The stored option name is not a form field, and for a model the
        # server does not describe it is all that keeps the instruction field.
        option = self._instruction_option
        super()._keep_input(user_input)
        if option is not None:
            self._data[CONF_INSTRUCTION_OPTION] = option

    def _speed_range(self) -> tuple[float, float] | None:
        """Return the speed field's bounds, or None to leave the field out.

        A server that reports options (v0.9.1+) says whether the model has
        speed control, clone models included. For an older server, or a
        model it did not list, the field is offered and the probe decides.
        """
        model = self._model
        if model is None or model.params is None:
            return SPEED_MIN, SPEED_MAX
        if (param := model.speed_param) is None:
            return None
        low = param.min if param.min is not None and param.min > 0 else SPEED_MIN
        high = (
            param.max
            if param.max is not None and param.max > low
            else max(SPEED_MAX, low)
        )
        return low, high

    def _check_options(self, data: dict[str, Any]) -> list[str]:
        if (model := self._model) is None:
            return []
        return check_speech_options(model, data.get(CONF_SPEED), speech_extra(data))

    async def _probe(self, data: dict[str, Any]) -> str | None:
        """Synthesize a short phrase with these settings.

        It catches settings the model rejects (some refuse ``speed`` or
        ``voice``) and gives the sample rate and channel count, which the
        streaming endpoint never reports. A model in streaming mode also
        answers a plain request with WAV, so one request serves both.
        """
        args = (data[CONF_MODEL], styled(data.get(CONF_STYLE), PROBE_TEXT))
        kwargs: dict[str, Any] = {
            "voice": data.get(CONF_VOICE) or None,
            "speed": data.get(CONF_SPEED),
            "extra": speech_extra(data),
        }
        try:
            fmt, _ = await self._client.synthesize(*args, **kwargs)
        except AudioCppError as err:
            return str(err)
        data[CONF_SAMPLE_RATE] = fmt.sample_rate
        data[CONF_CHANNELS] = fmt.channels
        if not data.get(CONF_STREAMING):
            return None
        # Some settings fail only when streaming (audio.cpp v0.9.8 refuses
        # output gain or limiting there): check up to the first audio chunk.
        try:
            async with aclosing(
                self._client.synthesize_stream(*args, **kwargs)
            ) as stream:
                if await anext(stream, None) is None:
                    return "Streaming: the server sent no audio"
        except AudioCppError as err:
            return f"Streaming: {err}"
        return None


class STTSubentryFlow(_EngineSubentryFlow):
    """Add or change an STT engine."""

    _tasks = frozenset({TASK_ASR})

    def _end_of_speech_range(self) -> tuple[int, int] | None:
        """Return the pause field's bounds, or None to leave the field out.

        Only a streaming model declaring the endpoint option can end a command
        on a pause. A model the server no longer lists keeps the field while a
        pause is stored, so a reconfigure does not silently drop it.
        """
        model = self._model
        if model is None:
            if CONF_END_OF_SPEECH in self._data:
                return END_OF_SPEECH_MIN, END_OF_SPEECH_MAX
            return None
        if not model.streaming or (param := model.endpoint_param) is None:
            return None
        low = max(END_OF_SPEECH_MIN, int(param.min or 0))
        high = int(param.max) if param.max and param.max > low else END_OF_SPEECH_MAX
        return low, max(high, low)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Languages and streaming for an STT engine."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {CONF_MODEL: self._data[CONF_MODEL], **user_input}
            data.setdefault(CONF_STREAMING, False)
            if not self._can_stream:
                data[CONF_STREAMING] = False
            if not (data[CONF_STREAMING] and self._end_of_speech_range()):
                data.pop(CONF_END_OF_SPEECH, None)
            elif CONF_END_OF_SPEECH in data:
                data[CONF_END_OF_SPEECH] = int(data[CONF_END_OF_SPEECH])
            if error := self._check_languages(data[CONF_LANGUAGES]):
                errors[CONF_LANGUAGES] = error
            else:
                return self._finish(data)
            self._keep_input(user_input)

        model = self._model
        fields: dict[Any, Any] = {
            probatio.Required(
                CONF_NAME, default=self._data.get(CONF_NAME, self._data[CONF_MODEL])
            ): TextSelector(),
            **self._language_field(),
        }
        if self._can_stream:
            fields[
                probatio.Required(
                    CONF_STREAMING,
                    default=self._data.get(
                        CONF_STREAMING, model is not None and model.streaming
                    ),
                )
            ] = BooleanSelector()
        # The default sends no language, which some models reject; a family
        # known to take one gets the language code.
        hint = (
            LANGUAGE_HINT_CODE
            if model is not None and model.family in _LANGUAGE_HINT_FAMILIES
            else LANGUAGE_HINT_NONE
        )
        fields[
            probatio.Required(
                CONF_LANGUAGE_HINT, default=self._data.get(CONF_LANGUAGE_HINT, hint)
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=LANGUAGE_HINTS,
                translation_key=CONF_LANGUAGE_HINT,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
        fields[probatio.Optional(CONF_PROMPT)] = TextSelector(
            TextSelectorConfig(multiline=True)
        )
        if (pause_range := self._end_of_speech_range()) is not None:
            fields[probatio.Optional(CONF_END_OF_SPEECH)] = NumberSelector(
                NumberSelectorConfig(
                    min=pause_range[0],
                    max=pause_range[1],
                    step=50,
                    unit_of_measurement="ms",
                    mode=NumberSelectorMode.BOX,
                )
            )
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(fields), self._data
            ),
            errors=errors,
            description_placeholders={"model": self._data[CONF_MODEL]},
        )
