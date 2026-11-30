from __future__ import annotations

from cti.schemas.ai import AiErrorCategory, AiModel
from cti.services.ai.base import (
    COMPLETION_TIMEOUT_SECONDS,
    AdapterUsage,
    AiAdapterError,
    AiProviderAdapter,
    CompletionOptions,
    make_ai_error,
    parse_json,
    sorted_models,
)

_NON_TEXT_MODEL_MARKERS = (
    "embedding",
    "tts",
    "whisper",
    "dall-e",
    "moderation",
    "transcribe",
    "realtime",
    "image",
    "audio",
    "search",
)


class OpenAiAdapter(AiProviderAdapter):
    _BASE_URL = "https://api.openai.com/v1"
    # ``max_tokens`` is deprecated and rejected by o-series reasoning models;
    # ``max_completion_tokens`` also bounds reasoning tokens, so the reservation
    # covers every billed output token.
    _MAX_TOKENS_FIELD = "max_completion_tokens"

    @staticmethod
    def _headers(api_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"}

    async def list_models(self, api_key: str) -> list[AiModel]:
        response = await self._request(
            "GET",
            f"{self._BASE_URL}/models",
            headers=self._headers(api_key),
        )
        payload = parse_json(response)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise AiAdapterError(make_ai_error(AiErrorCategory.PROVIDER_ERROR))

        models: list[AiModel] = []
        for item in payload["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            model_id = item["id"]
            if any(marker in model_id.casefold() for marker in _NON_TEXT_MODEL_MARKERS):
                continue
            models.append(AiModel(id=model_id, name=model_id))
        return sorted_models(models)

    async def complete(
        self,
        api_key: str,
        model: str,
        prompt: str,
        max_output_tokens: int,
        *,
        timeout: float = COMPLETION_TIMEOUT_SECONDS,
        options: CompletionOptions | None = None,
    ) -> AdapterUsage:
        self._require_web_support(model, options)
        return await self._post_message(
            f"{self._BASE_URL}/chat/completions",
            headers=self._headers(api_key),
            model=model,
            prompt=prompt,
            max_output_tokens=max_output_tokens,
            input_field="prompt_tokens",
            output_field="completion_tokens",
            timeout=timeout,
        )
