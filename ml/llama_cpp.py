"""Local llama.cpp inference for the Qwen detector."""

import json
import time
from urllib.parse import urlsplit

import httpx

from detection.ports import AttemptBudget
from detection.signals import CheckFailure, FailureCode, TechnicalStatus, is_identifier
from detection.worker import ERROR, TIMEOUT
from ml.ports import InferenceLimits
from ml.prompt import ChatMessage


_INSUFFICIENT = CheckFailure(TechnicalStatus.OK, FailureCode.INSUFFICIENT_DATA)


class LlamaCppEngine:
    def __init__(self, endpoint: str, model_alias: str, *, api_key: str | None = None):
        address = urlsplit(endpoint)
        if (address.scheme != 'http' or address.hostname not in ('127.0.0.1', '::1') or address.port is None
                or address.username is not None or address.path not in ('', '/') or address.query or address.fragment
                or not is_identifier(model_alias)):
            raise ValueError('INVALID_LOCAL_MODEL_ENDPOINT')
        self.model_alias = model_alias
        headers = {'Authorization': f'Bearer {api_key}'} if api_key else None
        self._http = httpx.Client(base_url=endpoint, headers=headers, trust_env=False)

    def close(self) -> None:
        self._http.close()

    def ready(self) -> bool:
        budget = AttemptBudget(time.monotonic() + 0.25)
        try:
            if self._json('GET', '/health', budget).get('status') != 'ok':
                return False
            models = self._json('GET', '/v1/models', budget)['data']
            return isinstance(models, list) and len(models) == 1 and models[0]['id'] == self.model_alias
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, RecursionError):
            return False

    def generate_json(
        self, messages: tuple[ChatMessage, ...], limits: InferenceLimits, budget: AttemptBudget,
        *, retry_invalid_json: bool,
    ) -> bytes | CheckFailure:
        try:
            prompt = self._json('POST', '/apply-template', budget, {
                'messages': [message.to_wire() for message in messages],
                'chat_template_kwargs': {'enable_thinking': False}, 'reasoning_effort': 'none',
            })['prompt']
            if not isinstance(prompt, str):
                return ERROR
            tokens = self._json('POST', '/tokenize', budget, {
                'content': prompt, 'add_special': True, 'parse_special': True,
            })['tokens']
            if not isinstance(tokens, list) or not tokens or any(type(token) is not int or token < 0 for token in tokens):
                return ERROR
            if len(tokens) > limits.max_input_tokens:
                return _INSUFFICIENT
            remaining_ms = int(budget.seconds_remaining() * 1000)
            if remaining_ms < 1:
                return TIMEOUT
            result = self._json('POST', '/completion', budget, {
                'prompt': tokens, 'n_predict': limits.max_output_tokens, 't_max_predict_ms': remaining_ms,
                'json_schema': {'type': 'object'}, 'temperature': 0, 'seed': int(retry_invalid_json),
                'stream': False, 'cache_prompt': False,
            })
            if result.get('truncated') or not isinstance(result.get('content'), str):
                return ERROR
            return result['content'].encode('utf-8')
        except (httpx.TimeoutException, TimeoutError):
            return TIMEOUT
        except (httpx.HTTPError, ValueError, TypeError, KeyError, RecursionError):
            return ERROR

    def _json(self, method, path, budget, body=None):
        remaining = budget.seconds_remaining()
        if remaining <= 0:
            raise TimeoutError
        content = bytearray()
        with self._http.stream(method, path, json=body, timeout=remaining) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=8192):
                if budget.seconds_remaining() <= 0:
                    raise TimeoutError
                content.extend(chunk)
                if len(content) > 128 * 1024:
                    raise ValueError('MODEL_RESPONSE_SIZE')
        if budget.seconds_remaining() <= 0:
            raise TimeoutError
        value = json.loads(content)
        if not isinstance(value, dict):
            raise ValueError('MODEL_RESPONSE_TYPE')
        return value
