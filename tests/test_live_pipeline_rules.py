import json

import httpx

from audit_copilot.agents import (
    DISCREPANCY_ANALYST_RULES,
    GROUNDED_FINDING_RULES,
)
from audit_copilot.config import Settings
from audit_copilot.models import EvidenceReport
from audit_copilot.providers import Budget, LLM


def test_five_role_pipeline_has_retry_headroom():
    # Five roles need five calls; three extra attempts cover transient 5xx retries.
    assert Settings().max_calls == 8
    assert Budget().max_calls == 8


def test_clean_and_discrepancy_prompt_rules_are_explicit():
    assert "category=clean" in GROUNDED_FINDING_RULES
    assert "raw physical-observation proof is absent" in GROUNDED_FINDING_RULES
    assert "empty evidence_ids" in DISCREPANCY_ANALYST_RULES


async def test_adjudicator_uses_the_same_pinned_model_at_temperature_zero(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-not-real")
    monkeypatch.setenv("GEMINI_ADJUDICATOR_MODEL", "different-unpinned-model")
    seen = {}

    def handle(request):
        seen["host"] = request.url.host
        seen["url"] = str(request.url)
        body = json.loads(request.content)
        seen["model"] = body["generationConfig"]["temperature"]
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-3.5-flash-lite-001",
                "candidates": [
                    {"content": {"parts": [{"text": '{"facts":[],"summary":"No evidence"}'}]}}
                ],
                "usageMetadata": {"totalTokenCount": 10},
            },
        )

    llm = LLM(
        Settings(provider="gemini", gemini_model="gemini-3.5-flash-lite"),
        transport=httpx.MockTransport(handle),
    )
    report = await llm.generate("Adjudicator: test", [], EvidenceReport)
    assert report.summary == "No evidence"
    assert seen["host"] == "generativelanguage.googleapis.com"
    assert "models/gemini-3.5-flash-lite:generateContent" in seen["url"]
    assert "different-unpinned-model" not in seen["url"]
    assert seen["model"] == 0
    assert llm.budget.usage[0]["model"] == "gemini-3.5-flash-lite-001"
