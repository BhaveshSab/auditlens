import json

import pytest

from audit_copilot.agents import (
    EvidenceAgent,
    FixtureLLM,
    PolicyAgent,
    quote_matches_evidence,
    quote_matches_policy,
)
from audit_copilot.demo import DemoAssetFlow
from audit_copilot.models import (
    Citation,
    Claim,
    Clause,
    Evidence,
    EvidenceReport,
    Fact,
    Finding,
    Investigate,
    PolicyRef,
    PolicyReport,
)
from audit_copilot.agents import ClaimVerifier

ARGS = Investigate(cycle_id="demo-cycle", item_id="demo-item", question="custody transfer review")

ASSET = {
    "assetTag": "AF-0025",
    "condition": "DAMAGED",
    "id": "asset-25",
    "status": "ALLOCATED",
}


def test_reordered_and_spaced_json_quotes_match_the_same_record():
    assert quote_matches_evidence(
        '{"status":"ALLOCATED","condition":"DAMAGED","id":"asset-25","assetTag":"AF-0025"}',
        ASSET,
    )
    assert quote_matches_evidence(
        '{"assetTag": "AF-0025", "condition": "DAMAGED", "id": "asset-25", "status": "ALLOCATED"}',
        ASSET,
    )
    # A fragment with a dropped opening quote/brace, as seen from Gemini.
    assert quote_matches_evidence(
        'status":"ALLOCATED","condition":"DAMAGED"', ASSET
    )
    # A single value and a nested object with reordered keys.
    assert quote_matches_evidence("ALLOCATED", ASSET)
    assert quote_matches_evidence(
        '{"items":[{"status":"ACTIVE","id":"alloc-1","holderUserId":"synthetic-custodian"}]}',
        {
            "items": [
                {
                    "holderUserId": "synthetic-custodian",
                    "id": "alloc-1",
                    "status": "ACTIVE",
                }
            ]
        },
    )
    # One list item copied without its {"items": [...]} wrapper.
    nested_source = {
        "items": [
            {
                "holderUserId": "synthetic-custodian",
                "id": "alloc-4",
                "status": "ACTIVE",
            }
        ]
    }
    assert quote_matches_evidence(
        '{"id":"alloc-4","status":"ACTIVE","holderUserId":"synthetic-custodian"}',
        nested_source,
    )
    assert not quote_matches_evidence(
        '{"id":"alloc-4","status":"MISSING","holderUserId":"synthetic-custodian"}',
        nested_source,
    )
    assert not quote_matches_evidence(
        '{"id":"alloc-9","status":"ACTIVE","holderUserId":"synthetic-custodian"}',
        nested_source,
    )


def test_fabricated_or_wrongly_paired_quotes_are_rejected():
    assert not quote_matches_evidence(
        '{"status":"DAMAGED","condition":"ALLOCATED"}', ASSET
    )
    assert not quote_matches_evidence('{"status":"MISSING"}', ASSET)
    assert not quote_matches_evidence("The asset is allocated.", ASSET)
    assert not quote_matches_evidence('{"items":[]}', {"items": [{"id": "x"}]})
    assert not quote_matches_evidence("VERIFIED", {"result": "MISSING"})


def test_policy_quote_allows_whitespace_only_not_paraphrase():
    text = "A transfer is not proof of physical presence."
    assert quote_matches_policy("A transfer is not proof\nof physical presence.", text)
    assert quote_matches_policy("A transfer is not proof of physical presence.", text)
    assert not quote_matches_policy("A transfer proves physical presence.", text)


async def test_evidence_agent_accepts_gemini_key_reordering_but_rejects_wrong_values():
    gateway = DemoAssetFlow()
    evidence = await EvidenceAgent(gateway, None).collect(ARGS)
    item = evidence[0]

    class Reordered(FixtureLLM):
        async def generate(self, role, payload, schema):
            if schema is EvidenceReport:
                reversed_item = {
                    key: item.data[key] for key in reversed(list(item.data))
                }
                return EvidenceReport(
                    facts=[
                        Fact(
                            evidence_id=item.id,
                            quote=json.dumps(reversed_item, separators=(",", ": ")),
                        )
                    ],
                    summary="Synthetic reordered quote.",
                )
            return await super().generate(role, payload, schema)

    report = await EvidenceAgent(gateway, Reordered()).summarize(evidence)
    assert report.facts[0].quote

    class Fabricated(FixtureLLM):
        async def generate(self, role, payload, schema):
            if schema is EvidenceReport:
                return EvidenceReport(
                    facts=[Fact(evidence_id=item.id, quote='{"result":"VERIFIED"}')],
                    summary="Synthetic wrong value.",
                )
            return await super().generate(role, payload, schema)

    with pytest.raises(ValueError, match="Evidence quote is not in fetched record"):
        await EvidenceAgent(gateway, Fabricated()).summarize(evidence)

    class FirstBadThenValid(FixtureLLM):
        def __init__(self):
            self.calls = []

        async def generate(self, role, payload, schema):
            if schema is EvidenceReport:
                self.calls.append(role)
                if len(self.calls) == 1:
                    return EvidenceReport(
                        facts=[Fact(evidence_id=item.id, quote='{"result":"VERIFIED"}')],
                        summary="Synthetic wrong value.",
                    )
                return EvidenceReport(
                    facts=[Fact(evidence_id=item.id, quote='"result":"MISSING"')],
                    summary="Synthetic corrected quote.",
                )
            return await super().generate(role, payload, schema)

    retrying = FirstBadThenValid()
    repaired = await EvidenceAgent(gateway, retrying).summarize(evidence)
    assert repaired.facts[0].quote == '"result":"MISSING"'
    assert len(retrying.calls) == 2
    assert "did not match the cited record" in retrying.calls[1]
    assert "E1=" in retrying.calls[1]


async def test_policy_agent_and_claim_verifier_use_the_same_rules():
    clause = Clause(
        id="P1",
        title="Custody",
        text="A transfer is not proof of physical presence.",
        source="synthetic-policy",
        department="ALL",
        jurisdiction="ALL",
        effective_from="2020-01-01",
        effective_to=None,
    )

    class SpacedPolicy(FixtureLLM):
        async def generate(self, role, payload, schema):
            if schema is PolicyReport:
                return PolicyReport(
                    refs=[
                        PolicyRef(
                            clause_id="P1",
                            quote="A transfer is not proof\nof physical presence.",
                        )
                    ],
                    summary="Synthetic spaced quote.",
                )
            return await super().generate(role, payload, schema)

    class Retrieval:
        async def search(self, query, limit=5, policy_context=None):
            return [clause]

    clauses, report = await PolicyAgent(Retrieval(), SpacedPolicy()).run(
        "custody transfer", policy_context={"department": "finance", "jurisdiction": "IN-RJ", "audit_date": "2026-01-01"}
    )
    assert report.refs[0].clause_id == "P1"

    evidence = [
        Evidence(
            id="E1",
            tool="get_asset",
            data=ASSET,
            record_hash="a" * 64,
        )
    ]
    finding = Finding(
        category="transferred",
        result="MISSING",
        cause="Review custody",
        evidence_ids=["E1"],
        policy_refs=[PolicyRef(clause_id="P1", quote=clause.text)],
        claims=[
            Claim(
                text="The asset status is allocated.",
                citations=[
                    Citation(
                        source_type="evidence",
                        source_id="E1",
                        quote='{"status":"ALLOCATED","condition":"DAMAGED"}',
                    )
                ],
            ),
            Claim(
                text="Wrong pairing.",
                citations=[
                    Citation(
                        source_type="evidence",
                        source_id="E1",
                        quote='{"status":"DAMAGED","condition":"ALLOCATED"}',
                    )
                ],
            ),
        ],
        confidence=0.5,
        recommended_action="Review manually",
    )
    checked = ClaimVerifier().run(finding, evidence, [clause])
    assert checked.claims[0].support_status == "citation_verified"
    assert checked.claims[1].support_status == "unsupported"
    assert checked.claims[1].support_reasons == ["quote_not_verbatim"]
