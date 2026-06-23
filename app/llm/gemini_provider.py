from __future__ import annotations

import asyncio
import json
import logging
import re

from google import genai
from google.genai import types

from app.config import get_settings
from app.llm.base import FilePatch, FixRequest, FixResponse, LLMProvider
from app.llm.prompts import PROPOSE_PATCHES_TOOL, SYSTEM_PROMPT, build_user_content

log = logging.getLogger(__name__)

_RETRY_AFTER_RE = re.compile(r"retry in ([\d.]+)\s*s", re.IGNORECASE)

# Gemini 2.5 Flash pricing (USD / 1M tokens). Free tier exists; for accounting set both to 0
# when ANTHROPIC-style cost tracking is not meaningful.
_PRICING = {
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
}


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(self) -> None:
        settings = get_settings()
        self.model = settings.gemini_model
        if not settings.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        self._api_key = settings.gemini_api_key
        # Client deliberately NOT cached: google-genai's async client binds to
        # the asyncio event loop on first use. The benchmark runner uses
        # asyncio.run() per case, which closes its loop afterwards. A cached
        # client then errors with "Event loop is closed" on the next case.
        # Re-creating per call costs ~50ms — fine for our scale.

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        client = genai.Client(api_key=self._api_key)
        user_text = build_user_content(
            error_category=request.error_category,
            error_log=request.error_log,
            project_tree=request.project_tree,
            pom_xml=request.pom_xml,
            files=[(f.path, f.content) for f in request.files],
            extra_context=request.extra_context,
        )

        # Gemini supports function-calling with JSON schema very similar to OpenAI/Anthropic.
        function_declaration = types.FunctionDeclaration(
            name=PROPOSE_PATCHES_TOOL["name"],
            description=PROPOSE_PATCHES_TOOL["description"],
            parameters=PROPOSE_PATCHES_TOOL["input_schema"],
        )

        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(function_declarations=[function_declaration])],
            tool_config=types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode="ANY")
            ),
        )

        # Free tier of Gemini 2.5 Flash caps at 20 RPM. On burst we hit 429.
        # The error message carries "Please retry in N.NNs"; honour it.
        response = await self._with_retry(client, user_text, config)

        tool_input = _extract_function_args(response)
        patches = [
            FilePatch(
                path=p["path"],
                new_content=p["new_content"],
                rationale=p.get("rationale", ""),
            )
            for p in tool_input.get("patches", [])
        ]

        usage = response.usage_metadata
        in_tok = getattr(usage, "prompt_token_count", 0) or 0
        out_tok = getattr(usage, "candidates_token_count", 0) or 0
        cost = _compute_cost(self.model, in_tok, out_tok)

        return FixResponse(
            patches=patches,
            rationale=tool_input.get("rationale", ""),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost,
            model=self.model,
        )


    async def _with_retry(self, client, user_text, config, *, max_attempts: int = 5):
        last_err: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return await client.aio.models.generate_content(
                    model=self.model,
                    contents=user_text,
                    config=config,
                )
            except Exception as e:  # google-genai wraps API errors broadly
                last_err = e
                msg = str(e)
                # Only retry on 429 / RESOURCE_EXHAUSTED.
                if "429" not in msg and "RESOURCE_EXHAUSTED" not in msg:
                    raise
                m = _RETRY_AFTER_RE.search(msg)
                # Parse "Please retry in 24.69s" if present, otherwise exp backoff.
                delay = float(m.group(1)) + 1.0 if m else min(60.0, 4.0 * attempt)
                log.warning(
                    "Gemini 429 (attempt %d/%d), sleeping %.1fs",
                    attempt, max_attempts, delay,
                )
                await asyncio.sleep(delay)
        # Exhausted retries — re-raise the last error.
        assert last_err is not None
        raise last_err


def _extract_function_args(response) -> dict:  # noqa: ANN001
    for cand in response.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            fn = getattr(part, "function_call", None)
            if fn and fn.name == PROPOSE_PATCHES_TOOL["name"]:
                args = fn.args
                # `args` is a proto Struct → dict-like; ensure plain dict
                if not isinstance(args, dict):
                    args = json.loads(json.dumps(args, default=dict))
                return dict(args)
    raise RuntimeError("Gemini did not return a propose_patches function call")


def _compute_cost(model: str, in_tok: int, out_tok: int) -> float:
    p = _PRICING.get(model, {"input": 0.0, "output": 0.0})
    return (in_tok * p["input"] + out_tok * p["output"]) / 1_000_000
