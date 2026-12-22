"""Talk to a language model: Claude through the Anthropic SDK, or any OpenAI-compatible endpoint.

GENIE_LLM picks the provider:
  anthropic    the Anthropic API. Credentials come from ANTHROPIC_API_KEY or an `ant auth login` profile.
  databricks   a Databricks model serving endpoint in your workspace (GENIE_MODEL = the endpoint's name).
  openai       any OpenAI-compatible server: vLLM, llama.cpp, Ollama ... (GENIE_LLM_BASE_URL, GENIE_LLM_API_KEY).
  none         no model. Only questions that match a verified example query word for word are answered.
  auto         databricks when the warehouse is Databricks, else anthropic when a key is set, else none.

Two roles: `model` writes and judges SQL, `fast_model` routes questions and writes summaries.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass

from .settings import Settings


class LLMError(RuntimeError):
    """The model could not answer. The message is safe to show to a user."""


@dataclass
class Usage:
    """Tokens of one question, added up across parallel calls."""
    calls: int = 0
    input: int = 0
    cached: int = 0
    output: int = 0

    def __post_init__(self):
        self._lock = threading.Lock()

    def add(self, input_: int, cached: int, output: int) -> None:
        with self._lock:
            self.calls, self.input = self.calls + 1, self.input + input_
            self.cached, self.output = self.cached + cached, self.output + output

    def to_dict(self) -> dict:
        return {"calls": self.calls, "input": self.input, "cached": self.cached, "output": self.output}


class LLM:
    """One method matters: complete(). The system text is the same for every question on a space, so it is cached."""
    name = "none"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.slots = threading.BoundedSemaphore(settings.max_llm_calls)

    @property
    def ready(self) -> bool:
        return self.name != "none"

    def complete(self, system: str, user: str, *, usage: Usage | None = None, fast: bool = False, schema: dict | None = None) -> str:
        with self.slots:
            text, counts = self._call(system, user, fast, schema)
        if usage:
            usage.add(*counts)
        return text

    def json(self, system: str, user: str, schema: dict, *, usage: Usage | None = None, fast: bool = True) -> dict:
        """A reply that follows the schema. Asks once more when it does not."""
        for attempt in (1, 2):
            data = parse_json(self.complete(system, user, usage=usage, fast=fast, schema=schema))
            if isinstance(data, dict) and all(k in data for k in schema["required"]):
                return data
        raise LLMError("The model returned an answer in an unexpected format.")

    def _call(self, system: str, user: str, fast: bool, schema: dict | None) -> tuple[str, tuple[int, int, int]]:
        raise LLMError("No language model is configured. Set GENIE_LLM and GENIE_MODEL (see genie_clone/docs/03-configure.md).")

    def models(self) -> list[str]:
        return []

    embed = None                                      # set to a function(list of texts) -> vectors when available


class AnthropicLLM(LLM):
    name = "anthropic"

    def __init__(self, settings: Settings):
        import anthropic
        super().__init__(settings)
        self.sdk = anthropic
        self.client = anthropic.Anthropic(timeout=settings.llm_timeout_s, max_retries=4)
        self._resolve = threading.Lock()

    def models(self) -> list[str]:
        return [m.id for m in self.client.models.list(limit=100)]

    def _model(self, fast: bool) -> str:
        """The configured model, or the newest one of the family when none is set. Pin a model in production."""
        with self._resolve:
            if not self.settings.model:
                self.settings.model = next(m for m in self.models() if "opus" in m)       # newest first
            if not self.settings.fast_model:
                self.settings.fast_model = self.settings.model
        return self.settings.fast_model if fast else self.settings.model

    def _call(self, system, user, fast, schema):
        config: dict = {"effort": "low" if fast else "medium"}
        if schema:
            config["format"] = {"type": "json_schema", "schema": schema}
        try:
            with self.client.beta.messages.stream(
                model=self._model(fast), max_tokens=32000, output_config=config,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            ) as stream:
                reply = stream.get_final_message()
        except self.sdk.AuthenticationError as e:
            raise LLMError("The model provider rejected the credentials.") from e
        except self.sdk.RateLimitError as e:
            raise LLMError("The model provider is rate limiting this app. Try again in a minute.") from e
        except self.sdk.APIStatusError as e:
            raise LLMError(f"The model provider returned an error ({e.status_code}): {e.message}") from e
        except self.sdk.APIConnectionError as e:
            raise LLMError("The model provider cannot be reached.") from e
        if reply.stop_reason == "refusal":
            raise LLMError("The model declined to answer this question.")
        if reply.stop_reason != "end_turn":
            raise LLMError(f"The model stopped early ({reply.stop_reason}).")
        u = reply.usage
        cached = u.cache_read_input_tokens or 0
        return ("".join(b.text for b in reply.content if b.type == "text"),
                (u.input_tokens + (u.cache_creation_input_tokens or 0) + cached, cached, u.output_tokens))


class OpenAICompatibleLLM(LLM):
    """Databricks model serving and self-hosted servers share the /chat/completions format."""

    def __init__(self, settings: Settings, name: str):
        import requests
        super().__init__(settings)
        self.name, self.session = name, requests.Session()
        self.session.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=settings.max_llm_calls))
        if name == "databricks":
            from databricks.sdk.core import Config
            self.config = Config()
            self.base = self.config.host.rstrip("/") + "/serving-endpoints"
        else:
            self.config, self.base = None, settings.llm_base_url.rstrip("/")
        if not self.base or not settings.model:
            raise LLMError("Set GENIE_MODEL" + ("" if self.base else " and GENIE_LLM_BASE_URL") + f" to use the {name} provider.")
        settings.fast_model = settings.fast_model or settings.model
        if settings.embed_model:
            self.embed = self._embed

    def _post(self, path: str, body: dict) -> dict:
        import requests
        key = os.environ.get("GENIE_LLM_API_KEY", "")
        headers = self.config.authenticate() if self.config else {"Authorization": f"Bearer {key}"} if key else {}
        for attempt in range(5):
            try:
                r = self.session.post(f"{self.base}/{path}", json=body, headers=headers, timeout=self.settings.llm_timeout_s)
            except requests.RequestException as e:
                raise LLMError(f"The model server cannot be reached ({type(e).__name__}).") from e
            if r.status_code in (429, 502, 503, 504) and attempt < 4:
                time.sleep(float(r.headers.get("retry-after") or 2 ** attempt))
                continue
            if not r.ok:
                raise LLMError(f"The model server returned an error ({r.status_code}): {r.text[:300]}")
            return r.json()
        raise LLMError("The model server is busy. Try again in a minute.")

    def _call(self, system, user, fast, schema):
        body = {"model": self.settings.fast_model if fast else self.settings.model, "max_tokens": 8000,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "reply", "schema": schema, "strict": True}}
        data = self._post("chat/completions", body)
        content = data["choices"][0]["message"].get("content") or ""
        if isinstance(content, list):                 # some endpoints return typed blocks
            content = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        u = data.get("usage") or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        return content, (u.get("prompt_tokens", 0), cached, u.get("completion_tokens", 0))

    def _embed(self, texts: list[str]) -> list[list[float]]:
        data = self._post("embeddings", {"model": self.settings.embed_model, "input": texts})["data"]
        return [d["embedding"] for d in sorted(data, key=lambda d: d["index"])]


def parse_json(text: str):
    """The JSON object in a reply, also when the model wrapped it in prose or a code fence."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None


def parse_sql(text: str) -> str:
    """The last SQL block in a reply: models that plan first put the final query last."""
    blocks = re.findall(r"```(?:\w+)?\s*\n?(.*?)```", text, re.S)
    if blocks:
        return blocks[-1].strip()
    found = re.search(r"\b(WITH|SELECT)\b.*", text, re.S | re.I)
    return found.group(0).strip() if found else ""


def open_llm(settings: Settings) -> LLM:
    kind = settings.llm
    if kind == "auto":
        if settings.warehouse == "databricks":
            kind = "databricks"
        else:
            kind = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "openai" if settings.llm_base_url else "none"
    if kind == "anthropic":
        return AnthropicLLM(settings)
    return LLM(settings) if kind == "none" else OpenAICompatibleLLM(settings, kind)
