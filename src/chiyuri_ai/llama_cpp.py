"""OpenAI-compatible adapter for a local llama.cpp server."""

from __future__ import annotations

import json
import os
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from chiyuri_ai.models import Capability, GenerationRequest, GenerationResult

_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new_url):
        return None


class LlamaCppServerAdapter:
    """Connects to llama-server without requiring a cloud account or SDK."""

    def __init__(
        self,
        base_url: str | None = None,
        model_id: str | None = None,
        timeout_seconds: float = 180,
    ) -> None:
        self.base_url = (base_url or os.getenv(
            "CHIYURI_LLAMACPP_URL", "http://127.0.0.1:8080"
        )).rstrip("/")
        self._model_id = model_id or os.getenv("CHIYURI_LLAMACPP_MODEL", "local-llm")
        self.timeout_seconds = timeout_seconds
        self._opener = build_opener(_NoRedirectHandler)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset({Capability.CHAT})

    def is_available(self) -> bool:
        try:
            request = Request(f"{self.base_url}/health", method="GET")
            with self._opener.open(request, timeout=1.5) as response:
                return 200 <= response.status < 300
        except (OSError, URLError, TimeoutError):
            return False

    def generate(self, request: GenerationRequest) -> GenerationResult:
        if request.capability not in self.capabilities:
            raise ValueError(f"Unsupported capability: {request.capability.value}")
        payload = {
            "model": self._model_id,
            "messages": (
                ([{"role": "system", "content": request.system_prompt}]
                 if request.system_prompt.strip() else [])
                + [{"role": "user", "content": request.prompt}]
            ),
            "temperature": float(request.options.get("temperature", 0.7)),
            "max_tokens": int(request.options.get("max_tokens", 1024)),
            "stream": False,
        }
        body = json.dumps(payload).encode("utf-8")
        http_request = Request(
            f"{self.base_url}/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(http_request, timeout=self.timeout_seconds) as response:
                response_body = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(response_body) > _MAX_RESPONSE_BYTES:
                    raise RuntimeError("llama.cpp response exceeded the size limit")
                result = json.loads(response_body.decode("utf-8"))
        except (OSError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"llama.cpp request failed: {exc}") from exc

        try:
            output = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("llama.cpp returned an unexpected response") from exc
        if not isinstance(output, str) or not output.strip():
            raise RuntimeError("llama.cpp returned an empty response")
        return GenerationResult(
            model_id=self._model_id,
            output=output.strip(),
            metadata={"usage": result.get("usage", {})},
        )
