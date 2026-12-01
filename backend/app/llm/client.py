"""
LLM adapter.

Every agent calls the LLM through `LLMClient` with:
  agent name, system prompt (from backend/prompts/<agent>.md), a structured
  JSON payload, and (for structured calls) a Pydantic output schema.

Implementations:
  * AzureOpenAIClient - Azure OpenAI chat completions in JSON mode. The output
    is validated against the schema; one repair retry is made on invalid JSON.
  * ScriptedLLM - offline, deterministic stand-in. It does NOT read the prompt;
    each agent registers a rule-based handler that receives the same payload.
    Used for tests and for running the app before a key is configured.
"""
from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from functools import lru_cache
from typing import Callable, TypeVar

from pydantic import BaseModel, ValidationError

from app.core.config import BACKEND_ROOT, get_settings

log = logging.getLogger("llm")
T = TypeVar("T", bound=BaseModel)
PROMPT_DIR = BACKEND_ROOT / "prompts"


class LLMError(Exception):
    pass


@lru_cache(maxsize=32)
def load_prompt(agent: str) -> str:
    return (PROMPT_DIR / f"{agent}.md").read_text(encoding="utf-8")


# Model tier per agent. "fast" = routing / extraction / phrasing (low latency),
# "smart" = explanations and code generation. reasoning_effort applies to
# GPT-5 / o-series deployments only.
AGENT_TIER = {"supervisor": ("fast", "minimal"), "parameter_extractor": ("fast", "low"), "clarifier": ("fast", "minimal"),
              "data_qa": ("fast", "minimal"), "data_analyst": ("smart", "low"), "result_explainer": ("smart", "low"),
              "infeasibility": ("smart", "low")}


class LLMClient(ABC):
    provider = "abstract"
    last_model: str | None = None   # model used by the most recent call (for the agent trace)

    @abstractmethod
    def structured(self, agent: str, payload: dict, schema: type[T]) -> T: ...

    @abstractmethod
    def text(self, agent: str, payload: dict) -> str: ...


class AzureOpenAIClient(LLMClient):
    provider = "azure_openai"

    def __init__(self):
        import re

        from openai import AzureOpenAI, OpenAI  # imported lazily so offline mode needs no key
        s = get_settings()
        self.deployment, self.temperature = s.azure_deployment, s.llm_temperature
        self.fast_deployment = s.azure_fast_deployment or s.azure_deployment
        if "/openai/v1" in s.azure_endpoint:
            # Azure AI Foundry / "v1" endpoints are OpenAI-compatible and take no api-version.
            # A pasted ".../openai/v1/responses" or ".../chat/completions" URL is trimmed to the base.
            base = re.sub(r"/(responses|chat/completions)/?$", "", s.azure_endpoint.rstrip("/"))
            self.client = OpenAI(base_url=base + "/", api_key=s.azure_api_key, timeout=s.llm_timeout_seconds,
                                 max_retries=2)
        else:
            self.client = AzureOpenAI(azure_endpoint=s.azure_endpoint, api_key=s.azure_api_key,
                                      api_version=s.azure_api_version, timeout=s.llm_timeout_seconds, max_retries=2)

    def _chat(self, agent: str, messages: list[dict], json_mode: bool) -> str:
        import re
        started = time.perf_counter()
        tier, effort = AGENT_TIER.get(agent, ("smart", "low"))
        model = self.fast_deployment if tier == "fast" else self.deployment
        kwargs = {"response_format": {"type": "json_object"}} if json_mode else {}
        if re.match(r"^(gpt-5|o\d)", model.lower()):
            kwargs["reasoning_effort"] = effort          # reasoning models: no custom temperature
        else:
            kwargs["temperature"] = self.temperature
        resp = self.client.chat.completions.create(model=model, messages=messages, **kwargs)
        self.last_model = model
        log.info("llm agent=%s model=%s ms=%d", agent, model, (time.perf_counter() - started) * 1000)
        return resp.choices[0].message.content or ""

    def structured(self, agent: str, payload: dict, schema: type[T]) -> T:
        system = (load_prompt(agent) + "\n\nReturn ONLY a JSON object that validates against this JSON schema:\n"
                  + json.dumps(schema.model_json_schema()))
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(payload, default=str)}]
        raw = self._chat(agent, messages, json_mode=True)
        try:
            return schema.model_validate_json(raw)
        except ValidationError as exc:  # one repair attempt with the validation error
            messages += [{"role": "assistant", "content": raw},
                         {"role": "user", "content": f"Your JSON was invalid: {exc.errors()[:3]}. Return corrected JSON only."}]
            raw = self._chat(agent, messages, json_mode=True)
            try:
                return schema.model_validate_json(raw)
            except ValidationError as exc2:
                raise LLMError(f"{agent} returned invalid output: {exc2.errors()[:2]}") from exc2

    def text(self, agent: str, payload: dict) -> str:
        messages = [{"role": "system", "content": load_prompt(agent)},
                    {"role": "user", "content": json.dumps(payload, default=str)}]
        return self._chat(agent, messages, json_mode=False).strip()


class ScriptedLLM(LLMClient):
    """Offline stand-in. Handlers are registered by the agent modules."""
    provider = "scripted"
    handlers: dict[str, Callable[[dict], object]] = {}

    @classmethod
    def register(cls, agent: str):
        def deco(fn):
            cls.handlers[agent] = fn
            return fn
        return deco

    def _call(self, agent: str, payload: dict):
        if agent not in self.handlers:
            raise LLMError(f"No scripted handler for agent {agent}")
        load_prompt(agent)  # fail fast if a prompt file is missing
        self.last_model = "scripted"
        return self.handlers[agent](payload)

    def structured(self, agent: str, payload: dict, schema: type[T]) -> T:
        out = self._call(agent, payload)
        return out if isinstance(out, schema) else schema.model_validate(out)

    def text(self, agent: str, payload: dict) -> str:
        return str(self._call(agent, payload))


def build_llm() -> LLMClient:
    provider = get_settings().effective_llm_provider
    if provider == "azure_openai":
        return AzureOpenAIClient()
    return ScriptedLLM()
