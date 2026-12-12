"""Live smoke test: one real request (about $0.002). Excluded by default.

    set -a; source .env; set +a; pytest -m live tests/live
"""
import os

import pytest

from llm import OpenRouter

pytestmark = pytest.mark.live


async def test_one_real_question_gets_an_answer():
    if not os.getenv("OPENROUTER_API_KEY"):
        pytest.skip("OPENROUTER_API_KEY is not set")
    result = await OpenRouter().ask_generic_question("Answer concisely.", "What does Stripe do?", 1.0)
    assert result.answer.strip() and result.input_tokens > 0 and result.output_tokens > 0
