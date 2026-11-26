"""HTTP client for the company LLM.

Two clients live here, chosen by `llm.use_openai_api` in server/config.json:

    LLMClient      (default) a plain HTTP request, built by hand -- see below.
    OpenAIClient   the same request, sent through the official `openai`
                   package instead. See its docstring for why the two are
                   not interchangeable in one respect: the ADAPTER methods
                   below apply ONLY to LLMClient.

LLMClient's transport, retry and error handling are complete and tested. What
is NOT complete -- because it depends on your local API description -- is the
request/response SHAPE. That is isolated in the methods marked ADAPTER:

    build_payload(messages, model, tools)   what we POST
    extract_text(payload)                   how we read a chat reply out
    extract_reply(payload)                  ... and a reply that may call tools
    tool_result_message(call, content)      how a tool's result goes back

Everything else should not need to change. Defaults follow the OpenAI-style
/v1/chat/completions shape, which most internal deployments (vLLM, Ollama,
LM Studio, TGI, Azure OpenAI, Gemini's OpenAI endpoint) already speak.

Two entry points, the same retry policy behind both:

    complete(messages, model)                  -> reply text (Chat turns)
    complete_with_tools(messages, tools, model) -> parse_reply() dict (Code turns)

Standard library only -- no `requests`. `http.client` rather than `urllib`
because urllib applies ONE timeout to both connecting and reading, and those
two failures mean very different things: a connect timeout means the server is
down, a read timeout means the model is just slow. We want to retry the first
and be patient with the second.

`OpenAIClient` is the one place this project imports something outside the
standard library, and only when `use_openai_api` is actually turned on --
`requirements.txt`'s "the server needs NOTHING from this file" claim stays
true for everyone who leaves it at the default. See `_import_openai_sdk()`.
"""

import http.client
import json
import os
import socket
import ssl
import time
import urllib.parse

# Retry these: the server is overloaded or briefly broken, not wrong.
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

# Cap on Retry-After. A server asking us to wait ten minutes is not something
# a user staring at a chat window will tolerate; fail fast and let them retry.
MAX_RETRY_AFTER = 30.0

# Read timeout for the startup GET /models. Listing models is cheap; a provider
# that cannot answer it in this long is not going to, and the server must not
# sit at startup for a full chat read_timeout before it starts taking requests.
MODELS_READ_TIMEOUT = 15.0


class LLMError(Exception):
    """A failed LLM call, classified so the caller knows what to tell the user.

    `detail` is for the log. `user_message()` is for the chat window -- it must
    never leak the endpoint, the key, or a stack trace.
    """

    USER_MESSAGES = {
        "config": "The language model is not configured yet.",
        "network": "Could not reach the language model. Is the server running?",
        "timeout": "The language model took too long to answer. Please try again.",
        "auth": "The language model rejected our credentials.",
        "rate_limit": "The language model is busy right now. Please try again in a moment.",
        "server": "The language model reported an error. Please try again.",
        "bad_response": "The language model returned something we could not read.",
        # Neither text nor a tool call -- Gemini's thinking models do this
        # when their hidden reasoning uses up llm.max_tokens.
        "empty_reply": "The language model sent an empty reply. Please try again; "
                       "if it keeps happening, raise llm.max_tokens in the server's config.json.",
        "request": "The language model rejected the request. Check the server log.",
        "refused": "The language model declined to answer that.",
    }

    def __init__(self, kind, detail, status=None):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.status = status

    def user_message(self):
        return self.USER_MESSAGES.get(self.kind, self.USER_MESSAGES["server"])

    def __str__(self):
        status = f" [HTTP {self.status}]" if self.status else ""
        return f"{self.kind}{status}: {self.detail}"


def _parse_retry_after(value):
    """Seconds to wait, from a Retry-After header. Only the numeric form."""
    try:
        return max(0.0, min(float(value), MAX_RETRY_AFTER))
    except (TypeError, ValueError):
        return None


class LLMClient:
    """One configured connection to the company LLM.

    Stateless between calls -- the conversation lives in ContextStore, and the
    full `messages` array is passed in on every call. That is deliberate: the
    server owns context window 2 and nothing else is allowed to decide what the
    model sees.
    """

    def __init__(self, settings):
        self.endpoint = (settings.get("endpoint") or "").strip()
        self.api_key = (settings.get("api_key") or "").strip()
        self.model = settings.get("model") or ""
        self.temperature = settings.get("temperature", 0.7)
        self.max_tokens = settings.get("max_tokens", 1024)
        self.connect_timeout = settings.get("connect_timeout", 10)
        self.read_timeout = settings.get("read_timeout", 120)
        self.max_retries = settings.get("max_retries", 3)
        self.backoff_seconds = settings.get("backoff_seconds", 1.0)
        self.verify_tls = settings.get("verify_tls", True)
        self.extra_headers = settings.get("extra_headers") or {}

        if not self.endpoint:
            raise LLMError("config", "llm.endpoint is empty")

        self._scheme, self._host, self._port, self._path = _split_url(self.endpoint)
        self.models_endpoint = (
            settings.get("models_endpoint") or ""
        ).strip() or _models_url_from_endpoint(self.endpoint)
        self._models_target = _split_url(self.models_endpoint)

    # -- ADAPTER: the methods that depend on your API --

    def build_payload(self, messages, model=None, tools=None):
        """Build the request body.

        `messages` is exactly what ContextStore.to_llm_messages() returns:
        [{"role": "system"|"user"|"assistant", "content": "..."}, ...]
        -- plus, during a Code turn, the assistant's tool calls and the
        "tool" results that answer them (see complete_with_tools()).

        `model` overrides the configured default for this one call, so the
        user can switch models per turn without a second client.

        `tools` is a list of OpenAI-style function definitions:
        [{"type": "function", "function": {"name", "description", "parameters"}}].
        None for an ordinary chat turn, which then goes out exactly as before.

        EDIT THIS to match your local API description. Common variations:
          - the field is `prompt` (a single string) instead of `messages`
          - the system prompt is a top-level `system` field, not a message
          - `max_tokens` is called `max_new_tokens` or `num_predict`
          - options are nested under an `options` or `parameters` object
        """
        payload = {
            "model": model or self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return {k: v for k, v in payload.items() if v not in ("", None)}

    def extract_text(self, payload):
        """Pull the assistant's reply text out of the response body.

        EDIT THIS to match your local API description. Raise LLMError with kind
        "bad_response" if the shape is not what you expect -- returning "" here
        would silently store an empty assistant turn in the context.
        """
        try:
            choice = payload["choices"][0]
            text = choice.get("message", {}).get("content")
            if text is None:
                text = choice.get("text")  # legacy /v1/completions shape
        except (KeyError, IndexError, TypeError):
            raise LLMError("bad_response", f"unexpected shape: {_shape(payload)}")

        if not isinstance(text, str) or not text.strip():
            raise LLMError("bad_response", f"empty reply: {_shape(payload)}")
        return text

    def extract_reply(self, payload):
        """Read a reply that may ask for tools. See parse_reply() for the shape.

        EDIT THIS alongside extract_text() if your API puts the message
        somewhere other than choices[0].message.
        """
        try:
            message = payload["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError("bad_response", f"unexpected shape: {_shape(payload)}")
        return parse_reply(message)

    def tool_result_message(self, call, content):
        """The message that answers one tool call, for the next request.

        EDIT THIS if your API wants tool results in another shape.
        """
        return tool_result_message(call, content)

    def build_headers(self):
        """Auth and content headers. EDIT if your API uses a different scheme
        (e.g. `api-key: <key>` for Azure, or `X-API-Key`)."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "bobi-bot/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)
        return headers

    # -- Transport (should not need editing) --

    def _connect(self, target=None, read_timeout=None):
        """Open a connection, honouring connect and read timeouts separately.

        `target` is a (scheme, host, port, path) tuple from _split_url(); the
        chat endpoint when omitted.
        """
        scheme, host, port, _ = target or (self._scheme, self._host, self._port, None)
        if scheme == "https":
            context = ssl.create_default_context()
            if not self.verify_tls:
                # Internal deployments often use a self-signed certificate.
                # This disables certificate checking -- acceptable only on a
                # trusted local network, never over the public internet.
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(
                host, port, timeout=self.connect_timeout, context=context
            )
        else:
            conn = http.client.HTTPConnection(
                host, port, timeout=self.connect_timeout
            )

        try:
            conn.connect()
        except (TimeoutError, socket.timeout):
            raise LLMError("network", f"connect timed out after {self.connect_timeout}s")
        except OSError as exc:
            raise LLMError("network", f"cannot reach {host}: {exc}")

        # Connected. From here the model may think for a long time.
        conn.sock.settimeout(read_timeout or self.read_timeout)
        return conn

    def _post(self, body, headers):
        conn = self._connect()
        try:
            conn.request("POST", self._path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), raw
        except (TimeoutError, socket.timeout):
            raise LLMError("timeout", f"no reply within {self.read_timeout}s")
        except (http.client.HTTPException, OSError) as exc:
            raise LLMError("network", f"transport failed: {exc}")
        finally:
            conn.close()

    def _backoff(self, attempt, retry_after):
        """Exponential backoff, unless the server told us how long to wait."""
        if retry_after is not None:
            return retry_after
        return self.backoff_seconds * (2**attempt)

    def _sleep(self, seconds):
        """Overridden in tests so the suite does not actually wait."""
        time.sleep(seconds)

    def complete(self, messages, model=None):
        """Send one context window and return the reply text.

        Raises LLMError on any failure. Never returns an empty string -- an
        empty assistant turn would poison the context for every later turn.
        """
        return self.extract_text(self._send(self.build_payload(messages, model)))

    def complete_with_tools(self, messages, tools, model=None):
        """Send one context window, offering the model `tools`.

        Returns parse_reply()'s dict: the reply text, the tool calls the model
        made, and the assistant message to append to `messages` before the
        tool results. Raises LLMError on any failure, including a reply with
        neither text nor tool calls.
        """
        return self.extract_reply(self._send(self.build_payload(messages, model, tools)))

    def _send(self, payload):
        """POST a payload with this project's retry policy; the decoded body."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = self.build_headers()

        for attempt in range(self.max_retries + 1):
            last_chance = attempt == self.max_retries
            try:
                status, response_headers, raw = self._post(body, headers)
            except LLMError as error:
                # A read timeout means the model is slow, not broken. Retrying
                # doubles the user's wait for the same likely outcome.
                if error.kind != "network" or last_chance:
                    raise
                self._sleep(self._backoff(attempt, None))
                continue

            if status == 200:
                return self._decode(raw)

            error = self._classify(status, raw)
            if status not in RETRYABLE_STATUS or last_chance:
                raise error
            retry_after = _parse_retry_after(response_headers.get("Retry-After"))
            self._sleep(self._backoff(attempt, retry_after))

        raise LLMError("server", "retries exhausted")  # unreachable

    def list_models(self):
        """The model ids the provider says are available right now.

        One GET to `models_endpoint` (by default the chat endpoint's base URL
        plus `/models`, i.e. `.../v1/models`), expecting the OpenAI list shape:
        {"object": "list", "data": [{"id": "...", "object": "model"}, ...]}.

        Not retried: this runs once at startup and the caller falls back to the
        configured list on any failure, so a retry loop would only delay the
        server taking requests. Raises LLMError.
        """
        target = self._models_target
        headers = self.build_headers()
        headers.pop("Content-Type", None)  # a GET has no body to describe

        conn = self._connect(target, read_timeout=min(self.read_timeout, MODELS_READ_TIMEOUT))
        try:
            conn.request("GET", target[3], headers=headers)
            response = conn.getresponse()
            status, raw = response.status, response.read()
        except (TimeoutError, socket.timeout):
            raise LLMError("timeout", "no model list within the timeout")
        except (http.client.HTTPException, OSError) as exc:
            raise LLMError("network", f"transport failed: {exc}")
        finally:
            conn.close()

        if status != 200:
            raise self._classify(status, raw)
        return _model_ids(self._decode(raw))

    def _decode(self, raw):
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LLMError("bad_response", f"not JSON: {exc}")

    def _classify(self, status, raw):
        detail = self._redact(raw.decode("utf-8", "replace")[:300].strip())
        return _classify_status(status, detail)

    def _redact(self, text):
        """The API key must never reach a log file or the chat window."""
        if self.api_key and self.api_key in text:
            text = text.replace(self.api_key, "***")
        return text


def _classify_status(status, detail):
    """Map an HTTP status to an LLMError kind.

    Shared by both clients so a 429 reads the same way to the user and the
    log whichever transport sent the request -- this mapping is a user-facing
    contract (see the skill's "Error kinds" table), not an implementation
    detail either client owns.
    """
    if status in (401, 403):
        return LLMError("auth", detail or "credentials rejected", status)
    if status == 429:
        return LLMError("rate_limit", detail or "rate limited", status)
    if status in (400, 404, 405, 415, 422):
        return LLMError("request", detail or "request rejected", status)
    return LLMError("server", detail or "upstream error", status)


def _split_url(url):
    """(scheme, host, port, path-with-query) for http.client, or LLMError."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise LLMError("config", f"unsupported scheme: {parsed.scheme!r}")
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return parsed.scheme, parsed.hostname, parsed.port, path


def _models_url_from_endpoint(endpoint):
    """Where the model list lives: the API base plus /models.

    `http://host/v1/chat/completions` -> `http://host/v1/models`, the
    OpenAI-compatible layout every provider this project targets uses. An API
    laid out differently sets `llm.models_endpoint` instead.
    """
    return _base_url_from_endpoint(endpoint) + "/models"


def _model_ids(payload):
    """The `id` of every entry in an OpenAI-style model list, in order.

    Entries without a usable id are skipped rather than failing the whole
    list; a body that is not a list at all is `bad_response`.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise LLMError("bad_response", f"model list has no 'data' array: {_shape(payload)}")

    ids = []
    for entry in data:
        model_id = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(model_id, str) and model_id.strip() and model_id.strip() not in ids:
            ids.append(model_id.strip())
    return ids


def _base_url_from_endpoint(endpoint):
    """The base URL the openai SDK wants.

    `llm.endpoint` is documented everywhere in this project as the FULL URL,
    including the path -- LLMClient posts to it verbatim. The SDK instead
    appends '/chat/completions' itself, so a configured endpoint that already
    ends in that suffix would otherwise get it twice. The trimming happens
    here, once, rather than asking the config to know in advance which of the
    two clients will end up reading it.
    """
    trimmed = endpoint.rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if trimmed.endswith(suffix):
            return trimmed[: -len(suffix)]
    return trimmed


def _import_openai_sdk():
    """Import `openai` (and httpx2, the transport it is built on) lazily.

    Only OpenAIClient.__init__ calls this, so a config that never sets
    `use_openai_api` never needs the package installed at all.
    """
    try:
        import openai
        import httpx2 as httpx
    except ImportError as exc:
        raise LLMError(
            "config",
            "llm.use_openai_api is true but the 'openai' package is not "
            f"installed ({exc}). Run: pip install openai",
        )
    return openai, httpx


def _extract_openai_text(response):
    """Pull the reply out of a parsed ChatCompletion object.

    Mirrors LLMClient.extract_text()'s emptiness guard for the same reason:
    returning "" here would store an empty assistant turn and re-send it on
    every later turn, quietly corrupting the whole conversation.
    """
    try:
        text = response.choices[0].message.content
    except (AttributeError, IndexError, TypeError):
        raise LLMError(
            "bad_response", f"unexpected shape from the openai SDK: {type(response).__name__}"
        )
    if not isinstance(text, str) or not text.strip():
        raise LLMError("bad_response", "empty reply from the openai SDK")
    return text


class OpenAIClient:
    """Same job as LLMClient, sent through the official `openai` package.

    `llm.use_openai_api: true` (server/config.json) switches to this. The two
    clients differ in TRANSPORT only: LLMClient already speaks the OpenAI Chat
    Completions shape by hand, over `http.client`; this class sends the
    identical request through the SDK instead, for an endpoint that wants a
    real client (some gateways behave differently for the SDK's own user
    agent) or an owner who would simply rather depend on it.

    **The ADAPTER methods do not apply here.** `build_payload`/`extract_text`
    on LLMClient are how that class supports a non-OpenAI-shaped API; the SDK
    always sends and expects the strict OpenAI Chat Completions shape, with no
    equivalent customisation point. Turning `use_openai_api` on against an API
    that needed those methods edited will not work -- use LLMClient for that.

    Retries, backoff and error classification stay OWNED BY THIS PROJECT
    rather than handed to the SDK's own (`max_retries=0` below): the SDK does
    not know about MAX_RETRY_AFTER, and leaving its retries on would run a
    second, uncoordinated retry loop on top of this one.
    """

    def __init__(self, settings):
        self.endpoint = (settings.get("endpoint") or "").strip()
        self.api_key = (settings.get("api_key") or "").strip()
        self.model = settings.get("model") or ""
        self.temperature = settings.get("temperature", 0.7)
        self.max_tokens = settings.get("max_tokens", 1024)
        self.connect_timeout = settings.get("connect_timeout", 10)
        self.read_timeout = settings.get("read_timeout", 120)
        self.max_retries = settings.get("max_retries", 3)
        self.backoff_seconds = settings.get("backoff_seconds", 1.0)
        self.verify_tls = settings.get("verify_tls", True)
        self.extra_headers = settings.get("extra_headers") or {}

        if not self.endpoint:
            raise LLMError("config", "llm.endpoint is empty")
        # LLMClient tolerates an empty key -- it just omits the Authorization
        # header, useful for an unauthenticated local model. The SDK refuses
        # to construct at all without one. Surfacing that here, once, as a
        # clear config error beats a confusing 401 from the real endpoint.
        if not self.api_key:
            raise LLMError(
                "config",
                "llm.api_key (or the environment variable named by "
                "llm.api_key_env) is empty, and the openai package will not "
                "start without one",
            )

        openai, httpx = _import_openai_sdk()
        self._openai = openai
        self._httpx = httpx

        http_client = None
        if not self.verify_tls:
            # Internal deployments often use a self-signed certificate. This
            # disables certificate checking -- acceptable only on a trusted
            # local network, never over the public internet. Same setting,
            # same warning, as LLMClient._connect().
            http_client = httpx.Client(verify=False)

        self._sdk = openai.OpenAI(
            api_key=self.api_key,
            base_url=_base_url_from_endpoint(self.endpoint),
            max_retries=0,
            http_client=http_client,
        )

    def _sleep(self, seconds):
        """Overridden in tests so the suite does not actually wait."""
        time.sleep(seconds)

    def _backoff(self, attempt, retry_after):
        if retry_after is not None:
            return retry_after
        return self.backoff_seconds * (2**attempt)

    def _redact(self, text):
        """The API key must never reach a log file or the chat window."""
        if self.api_key and self.api_key in text:
            text = text.replace(self.api_key, "***")
        return text

    def _phase(self, exc):
        """"network" (retry) or "timeout" (do not) -- LLMClient's own
        connect-phase-vs-read-phase distinction, reconstructed from the SDK.

        The openai SDK collapses every transport failure into
        APIConnectionError, or its subclass APITimeoutError for anything
        httpx itself classifies as a timeout -- which loses the phase
        LLMClient relies on (see the module docstring on connect vs read
        timeouts). httpx chains the original exception onto `__cause__`
        (PEP 3134) and names its timeout subclasses by phase (ConnectTimeout,
        ReadTimeout, WriteTimeout, PoolTimeout); confirmed against a real
        local server for both phases before relying on it here. Only a
        read/write/pool timeout means the model itself is slow -- a connect
        timeout or an outright refusal means nothing is listening yet, which
        is exactly LLMClient's "network" case, retried the same way a fresh
        connection attempt would be.
        """
        cause = type(exc.__cause__).__name__ if exc.__cause__ else ""
        return "timeout" if cause in ("ReadTimeout", "WriteTimeout", "PoolTimeout") else "network"

    def complete(self, messages, model=None):
        """Send one context window and return the reply text.

        Raises LLMError on any failure, and never returns an empty string --
        the same contract as LLMClient.complete(), which this mirrors exactly
        so server/main.py does not need to know which client it is holding.
        """
        return _extract_openai_text(self._create(messages, model))

    def complete_with_tools(self, messages, tools, model=None):
        """Same contract as LLMClient.complete_with_tools(), through the SDK."""
        response = self._create(messages, model, tools)
        try:
            message = response.choices[0].message
        except (AttributeError, IndexError, TypeError):
            raise LLMError(
                "bad_response", f"unexpected shape from the openai SDK: {type(response).__name__}"
            )
        # A plain dict, so parse_reply() reads both clients' replies the same
        # way -- and the SDK keeps fields it does not know about (a provider's
        # own extras on a tool call) when dumping, which is what lets them go
        # back unchanged on the next request.
        dump = getattr(message, "model_dump", None)
        return parse_reply(dump(exclude_none=True) if callable(dump) else message)

    def tool_result_message(self, call, content):
        return tool_result_message(call, content)

    def _create(self, messages, model=None, tools=None):
        """One chat.completions.create() with this project's retry policy."""
        timeout = self._httpx.Timeout(self.read_timeout, connect=self.connect_timeout)
        extra = {"tools": tools, "tool_choice": "auto"} if tools else {}

        for attempt in range(self.max_retries + 1):
            last_chance = attempt == self.max_retries
            try:
                response = self._sdk.chat.completions.create(
                    model=model or self.model,
                    messages=messages,
                    temperature=self.temperature,
                    max_tokens=self.max_tokens,
                    timeout=timeout,
                    extra_headers=self.extra_headers or None,
                    **extra,
                )
            except self._openai.APIStatusError as exc:
                detail = self._redact(str(exc)[:300])
                error = _classify_status(exc.status_code, detail)
                if exc.status_code not in RETRYABLE_STATUS or last_chance:
                    raise error
                retry_after = _parse_retry_after(
                    exc.response.headers.get("Retry-After") if exc.response is not None else None
                )
                self._sleep(self._backoff(attempt, retry_after))
                continue
            except self._openai.APIConnectionError as exc:
                # A read timeout means the model is slow, not broken. Retrying
                # doubles the user's wait for the same likely outcome -- the
                # same reasoning LLMClient.complete() applies to its own
                # network-vs-timeout split.
                if self._phase(exc) == "timeout":
                    raise LLMError("timeout", f"no reply within {self.read_timeout}s")
                if last_chance:
                    raise LLMError(
                        "network", f"cannot reach {self.endpoint}: {self._redact(str(exc))}"
                    )
                self._sleep(self._backoff(attempt, None))
                continue
            except self._openai.OpenAIError as exc:
                # Anything else the SDK itself raises (a request it refused to
                # even send, a response it could not parse). Not ours to
                # retry, and not safe to leave uncaught: every claimed request
                # must get a response (see AGENTS.md / HANDOFF.md), and an
                # exception escaping complete() would leave this one claimed
                # with none.
                raise LLMError("bad_response", self._redact(str(exc)[:300]))

            return response

        raise LLMError("server", "retries exhausted")  # unreachable

    def list_models(self):
        """Same contract as LLMClient.list_models(), through the SDK.

        The SDK always lists from `base_url + /models`; `llm.models_endpoint`
        is a LLMClient-only override, for the same reason the ADAPTER methods
        are (see the class docstring).
        """
        timeout = self._httpx.Timeout(
            min(self.read_timeout, MODELS_READ_TIMEOUT), connect=self.connect_timeout
        )
        try:
            page = self._sdk.models.list(
                timeout=timeout, extra_headers=self.extra_headers or None
            )
        except self._openai.APIStatusError as exc:
            raise _classify_status(exc.status_code, self._redact(str(exc)[:300]))
        except self._openai.APIConnectionError as exc:
            if self._phase(exc) == "timeout":
                raise LLMError("timeout", "no model list within the timeout")
            raise LLMError(
                "network", f"cannot reach {self.endpoint}: {self._redact(str(exc))}"
            )
        except self._openai.OpenAIError as exc:
            raise LLMError("bad_response", self._redact(str(exc)[:300]))

        entries = getattr(page, "data", None)
        if not isinstance(entries, list):
            raise LLMError("bad_response", "model list from the openai SDK has no data")
        return _model_ids(
            {"data": [{"id": getattr(entry, "id", None)} for entry in entries]}
        )


def _shape(payload):
    """Describe a response body for the log without dumping the whole thing."""
    if isinstance(payload, dict):
        return "keys=" + ",".join(sorted(payload)[:8])
    return type(payload).__name__


def _content_text(content):
    """Reply text from a message's `content`: a string, None, or (some
    providers) a list of {"type": "text", "text": ...} parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _parse_arguments(raw):
    """A tool call's arguments as a dict, or None if they are not a JSON object.

    OpenAI sends them as a JSON string; some compatible servers send the
    object itself. None is not an error here -- the model wrote bad JSON, and
    the agent loop tells it so in the tool result rather than failing the turn.
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_reply(message):
    """One assistant message, as the agent loop needs it. Shared by both clients.

    Returns:
        {
          "text": "...",                 # may be "" when the model only calls tools
          "tool_calls": [{"id", "name", "arguments": dict | None,
                          "raw_arguments": str}],
          "assistant_message": {...},    # append to `messages` as-is, then one
                                         # tool_result_message() per call
        }

    The tool calls in `assistant_message` are the provider's own, unchanged:
    some attach fields of their own to a call (Gemini's thought signatures,
    for one) and reject the next request if those do not come back. Only a
    missing id is filled in, so the result can name the call it answers.

    Raises LLMError("empty_reply") for a message with neither text nor tool
    calls -- returning that would store an empty assistant turn.
    """
    if not isinstance(message, dict):
        raise LLMError("bad_response", f"message is a {type(message).__name__}")

    text = _content_text(message.get("content"))
    raw_calls = message.get("tool_calls") or []
    if not isinstance(raw_calls, list):
        raise LLMError("bad_response", "tool_calls is not a list")

    calls, echoed = [], []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            raise LLMError("bad_response", f"tool call {index} is a {type(raw).__name__}")
        raw = dict(raw)
        if not isinstance(raw.get("id"), str) or not raw["id"]:
            raw["id"] = f"call_{index}"
        function = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        arguments = function.get("arguments")
        calls.append({
            "id": raw["id"],
            "name": function.get("name") if isinstance(function.get("name"), str) else "",
            "arguments": _parse_arguments(arguments),
            "raw_arguments": arguments if isinstance(arguments, str)
            else json.dumps(arguments, ensure_ascii=False),
        })
        echoed.append(raw)

    if not calls and not text.strip():
        raise LLMError("empty_reply", "empty reply: no text and no tool calls")

    assistant = {"role": "assistant", "content": text or None}
    if echoed:
        assistant["tool_calls"] = echoed
    return {"text": text, "tool_calls": calls, "assistant_message": assistant}


def tool_result_message(call, content):
    """The OpenAI-shaped message answering one tool call."""
    return {"role": "tool", "tool_call_id": call["id"], "content": str(content)}


def make_client(config, environ=None):
    """Build a client from server config, or return None to stay on the stub.

    Returning None rather than raising is deliberate: a fresh clone with no
    endpoint filled in should still run end-to-end against the stub, so the
    queue, the UI and the context store stay testable before anyone has
    credentials.

    `llm.use_openai_api` chooses which client: false (the default, and the
    only thing a fresh clone can run without installing anything extra) is
    LLMClient's hand-rolled request; true is OpenAIClient, sent through the
    `openai` package. It must be a real boolean -- the string "false" is
    *true* in Python, and silently switching transport because of a stray
    pair of quotes is not a failure anyone would think to look for, so
    anything else is refused here rather than guessed at (the same rule
    `app/main.py` applies to `web_mode`, for the same reason).
    """
    settings = dict(config.get("llm") or {})
    if not settings.get("enabled") or not (settings.get("endpoint") or "").strip():
        return None

    if not settings.get("api_key"):
        env_var = settings.get("api_key_env")
        if env_var:
            environ = os.environ if environ is None else environ
            settings["api_key"] = environ.get(env_var, "")

    use_openai_api = settings.get("use_openai_api", False)
    if not isinstance(use_openai_api, bool):
        raise LLMError(
            "config",
            f"llm.use_openai_api must be true or false, not {use_openai_api!r}",
        )

    return OpenAIClient(settings) if use_openai_api else LLMClient(settings)
