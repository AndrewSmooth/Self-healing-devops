"""Deterministic LLM provider for demos, integration tests, and CI without API costs.

Reads a JSON file with an ordered list of canned responses; returns them in
sequence on each call. Useful for forcing a specific multi-iteration scenario
(e.g. iter 1 makes a partial fix, iter 2 finishes the job).

Configure via env:
    LLM_PROVIDER=mock
    MOCK_RESPONSES_PATH=/app/tests/fixtures/mock_responses/two_iter.json
    MOCK_CURSOR_PATH=/workdir/mock_cursor.txt   # optional, persists position across calls

JSON schema (list of responses):
[
  {
    "rationale": "fix the missing semicolon, leave the typo for next iteration",
    "patches": [
      {"path": "src/main/java/com/example/Calculator.java",
       "new_content": "...full file...",
       "rationale": "..."}
    ],
    "input_tokens": 1234,
    "output_tokens": 456,
    "cost_usd": 0.0,
    "model": "mock-v1"
  },
  ...
]
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from app.llm.base import FilePatch, FixRequest, FixResponse, LLMProvider


class MockProvider(LLMProvider):
    name = "mock"
    model = "mock-v1"

    def __init__(self) -> None:
        path = os.environ.get("MOCK_RESPONSES_PATH")
        if not path:
            raise RuntimeError("MOCK_RESPONSES_PATH env is not set")
        responses_path = Path(path)
        if not responses_path.is_file():
            raise RuntimeError(f"MOCK_RESPONSES_PATH does not exist: {responses_path}")
        self._responses: list[dict] = json.loads(responses_path.read_text(encoding="utf-8"))
        self._cursor_path = Path(
            os.environ.get("MOCK_CURSOR_PATH", "/workdir/mock_cursor.txt")
        )

    async def propose_fix(self, request: FixRequest) -> FixResponse:
        idx = self._read_cursor()
        if idx >= len(self._responses):
            raise RuntimeError(
                f"MockProvider exhausted: cursor={idx}, responses={len(self._responses)}"
            )
        data = self._responses[idx]
        self._write_cursor(idx + 1)

        return FixResponse(
            patches=[
                FilePatch(
                    path=p["path"],
                    new_content=p["new_content"],
                    rationale=p.get("rationale", ""),
                )
                for p in data.get("patches", [])
            ],
            rationale=data.get("rationale", ""),
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            cost_usd=float(data.get("cost_usd", 0.0)),
            model=str(data.get("model", self.model)),
        )

    def _read_cursor(self) -> int:
        if not self._cursor_path.is_file():
            return 0
        try:
            return int(self._cursor_path.read_text(encoding="utf-8").strip() or "0")
        except ValueError:
            return 0

    def _write_cursor(self, value: int) -> None:
        self._cursor_path.parent.mkdir(parents=True, exist_ok=True)
        self._cursor_path.write_text(str(value), encoding="utf-8")
