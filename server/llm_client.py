"""HTTP client for the company LLM.

The transport, retry and error handling below are complete and tested. What is
NOT complete -- because it depends on your local API description -- is the
request/response SHAPE. That is isolated in exactly two methods, marked ADAPTER:

    build_payload(messages)   what we POST
    extract_text(payload)     how we read the reply out

Everything else should not need to change. Defaults follow the OpenAI-style
/v1/chat/completions shape, which most internal deployments (vLLM, Ollama,
LM Studio, TGI, Azure OpenAI) already speak.

Standard library only -- no `requests`. `http.client` rather than `urllib`
because urllib applies ONE timeout to both connecting and reading, and those
two failures mean very different things: a connect timeout means the server is
down, a read timeout means the model is just slow. We want to retry the first
and be patient with the second.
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

        parsed = urllib.parse.urlsplit(self.endpoint)
        if parsed.scheme not in ("http", "https"):
            raise LLMError("config", f"unsupported scheme: {parsed.scheme!r}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port
        self._path = parsed.path or "/"
        if parsed.query:
            self._path += "?" + parsed.query

    # -- ADAPTER: the only two methods that depend on your API --

    def build_payload(self, messages, model=None):
        """Build the request body.

        `messages` is exactly what ContextStore.to_llm_messages() returns:
        [{"role": "system"|"user"|"assistant", "content": "..."}, ...]

        `model` overrides the configured default for this one call, so the
        user can switch models per turn without a second client.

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

    def _connect(self):
        """Open a connection, honouring connect and read timeouts separately."""
        if self._scheme == "https":
            context = ssl.create_default_context()
            if not self.verify_tls:
                # Internal deployments often use a self-signed certificate.
                # This disables certificate checking -- acceptable only on a
                # trusted local network, never over the public internet.
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(
                self._host, self._port, timeout=self.connect_timeout, context=context
            )
        else:
            conn = http.client.HTTPConnection(
                self._host, self._port, timeout=self.connect_timeout
            )

        try:
            conn.connect()
        except (TimeoutError, socket.timeout):
            raise LLMError("network", f"connect timed out after {self.connect_timeout}s")
        except OSError as exc:
            raise LLMError("network", f"cannot reach {self._host}: {exc}")

        # Connected. From here the model may think for a long time.
        conn.sock.settimeout(self.read_timeout)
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
        body = json.dumps(
            self.build_payload(messages, model), ensure_ascii=False
        ).encode("utf-8")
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
                return self.extract_text(self._decode(raw))

            error = self._classify(status, raw)
            if status not in RETRYABLE_STATUS or last_chance:
                raise error
            retry_after = _parse_retry_after(response_headers.get("Retry-After"))
            self._sleep(self._backoff(attempt, retry_after))

        raise LLMError("server", "retries exhausted")  # unreachable

    def _decode(self, raw):
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LLMError("bad_response", f"not JSON: {exc}")

    def _classify(self, status, raw):
        detail = self._redact(raw.decode("utf-8", "replace")[:300].strip())
        if status in (401, 403):
            return LLMError("auth", detail or "credentials rejected", status)
        if status == 429:
            return LLMError("rate_limit", detail or "rate limited", status)
        if status in (400, 404, 405, 415, 422):
            return LLMError("request", detail or "request rejected", status)
        return LLMError("server", detail or "upstream error", status)

    def _redact(self, text):
        """The API key must never reach a log file or the chat window."""
        if self.api_key and self.api_key in text:
            text = text.replace(self.api_key, "***")
        return text


def _shape(payload):
    """Describe a response body for the log without dumping the whole thing."""
    if isinstance(payload, dict):
        return "keys=" + ",".join(sorted(payload)[:8])
    return type(payload).__name__


def make_client(config, environ=None):
    """Build a client from server config, or return None to stay on the stub.

    Returning None rather than raising is deliberate: a fresh clone with no
    endpoint filled in should still run end-to-end against the stub, so the
    queue, the UI and the context store stay testable before anyone has
    credentials.
    """
    settings = dict(config.get("llm") or {})
    if not settings.get("enabled") or not (settings.get("endpoint") or "").strip():
        return None

    if not settings.get("api_key"):
        env_var = settings.get("api_key_env")
        if env_var:
            environ = os.environ if environ is None else environ
            settings["api_key"] = environ.get(env_var, "")

    return LLMClient(settings)
