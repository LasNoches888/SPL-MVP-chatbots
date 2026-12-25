"""Hugging Face model backend for the two chat demos.

The default model is the public Hugging Face instruction-tuned model
``Qwen/Qwen2.5-1.5B-Instruct`` (Apache-2.0).  It is served locally through an
OpenAI-compatible llama.cpp/Ollama/vLLM endpoint; this client never sends
prompts to a third-party hosted API by itself.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

DEFAULT_MODEL = 'Qwen/Qwen2.5-1.5B-Instruct'
DEFAULT_ENDPOINT = 'http://127.0.0.1:58084/v1'


class ModelError(RuntimeError):
    """The Hugging Face chat endpoint is unavailable or returned an invalid reply."""


@dataclass(frozen=True)
class HuggingFaceChat:
    endpoint: str = os.environ.get('SPL_CHAT_MODEL_ENDPOINT', DEFAULT_ENDPOINT)
    model: str = os.environ.get('SPL_CHAT_MODEL', DEFAULT_MODEL)
    api_key: str | None = None
    timeout_seconds: float = 90.0

    def _url(self, suffix: str) -> str:
        base = self.endpoint.rstrip('/')
        if not base.endswith('/v1'):
            base += '/v1'
        return base + suffix

    def reply(self, system: str, messages: list[dict[str, str]], *, max_tokens: int = 256) -> str:
        """Send a bounded chat completion and return the assistant text."""
        body = {
            'model': self.model,
            'messages': [{'role': 'system', 'content': system}, *messages],
            'temperature': 0.2,
            'max_tokens': max_tokens,
            'stream': False,
        }
        headers = {'Authorization': f'Bearer {self.api_key}'} if self.api_key else None
        try:
            with httpx.Client(timeout=self.timeout_seconds, trust_env=False) as client:
                response = client.post(self._url('/chat/completions'), json=body, headers=headers)
                response.raise_for_status()
                payload = response.json()
            choices = payload.get('choices')
            if not isinstance(choices, list) or len(choices) != 1:
                raise ModelError('MODEL_RESPONSE_INVALID')
            message = choices[0].get('message') if isinstance(choices[0], dict) else None
            content = message.get('content') if isinstance(message, dict) else None
            if not isinstance(content, str) or not content.strip():
                raise ModelError('MODEL_EMPTY_REPLY')
            return content.strip()
        except ModelError:
            raise
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
            raise ModelError('MODEL_UNAVAILABLE') from exc

    def health(self) -> bool:
        try:
            response = httpx.get(self._url('/models'), timeout=2.0, trust_env=False)
            if response.status_code != 200:
                return False
            models = response.json().get('data', [])
            return any(isinstance(item, dict) and item.get('id') == self.model for item in models)
        except Exception:
            return False
