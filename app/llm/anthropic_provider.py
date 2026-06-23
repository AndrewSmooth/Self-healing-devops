from __future__ import annotations

from anthropic import AsyncAnthropic

from app.config import get_settings
from app.llm.base import FilePatch, FixRequest, FixResponse, LLMProvider
from app.llm.prompts import PROPOSE_PATCHES_TOOL, SYSTEM_PROMPT, build_user_content

# Claude Sonnet 4.6 pricing as of 2026-05 (USD per 1M tokens).
_PRICING = {
    "claude-sonnet-4-6": {
        "input": 3.00,
        "output": 15.00,
        "cache_write": 3.75,
        "cache_read": 0.30,
    },
}


class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def __init__(self) -> None:
        settings = get_settings()
        self.model = settings.anthropic_model
        if not settings.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        self._client = AsyncAnthropic(api_key=settings.anthropic_api_key)

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        user_text = build_user_content(
            error_category=request.error_category,
            error_log=request.error_log,
            project_tree=request.project_tree,
            pom_xml=request.pom_xml,
            files=[(f.path, f.content) for f in request.files],
            extra_context=request.extra_context,
        )

        response = await self._client.messages.create(
            model=self.model,
            max_tokens=8000,
            system=[
                {
                    "type": "text",
                    "text": SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            tools=[PROPOSE_PATCHES_TOOL],
            tool_choice={"type": "tool", "name": "propose_patches"},
            messages=[{"role": "user", "content": user_text}],
        )

        tool_input = _extract_tool_input(response)
        patches = [
            FilePatch(
                path=p["path"],
                new_content=p["new_content"],
                rationale=p.get("rationale", ""),
            )
            for p in tool_input.get("patches", [])
        ]

        usage = response.usage
        cost = _compute_cost(self.model, usage)

        return FixResponse(
            patches=patches,
            rationale=tool_input.get("rationale", ""),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=cost,
            model=self.model,
        )


def _extract_tool_input(response) -> dict:  # noqa: ANN001 — anthropic types
    for block in response.content:
        if getattr(block, "type", None) == "tool_use" and block.name == "propose_patches":
            return block.input
    raise RuntimeError(
        f"Model did not call propose_patches tool. stop_reason={response.stop_reason}"
    )


def _compute_cost(model: str, usage) -> float:  # noqa: ANN001
    p = _PRICING.get(model, _PRICING["claude-sonnet-4-6"])
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    # `input_tokens` from Anthropic excludes cached tokens.
    return (
        usage.input_tokens * p["input"]
        + usage.output_tokens * p["output"]
        + cache_write * p["cache_write"]
        + cache_read * p["cache_read"]
    ) / 1_000_000
