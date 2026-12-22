import pytest

from pydantic import ValidationError

from audit_copilot.agents import (
    Adjudicator,
    ClaimVerifier,
    DiscrepancyAnalyst,
    EvidenceAgent,
    FixtureLLM,
    PolicyAgent,
    ReviewPacketAgent,
    RoleRefusal,
    investigate,
    investigate_single,
    policy_context_from_evidence,
)
from audit_copilot.demo import DemoAssetFlow
from audit_copilot.models import (
    Citation,
    Claim,
    ClaimVerification,
    EvidenceReport,
    Investigate,
    ReviewPacket,
    VerificationReport,
)
from audit_copilot.retrieval import DemoRetrieval

ARGS = Investigate(cycle_id="demo-cycle", item_id="demo-item", question="custody transfer review")


async def source_bundle():
    gateway = DemoAssetFlow()
    evidence = await EvidenceAgent(gateway, None).collect(ARGS)
    context = policy_context_from_evidence(evidence)
    clauses = await DemoRetrieval().search(ARGS.question, policy_context=context)
    assert clauses
    evidence_report = await EvidenceAgent(gateway, FixtureLLM()).summarize(evidence)
    policy_agent = PolicyAgent(DemoRetrieval(), FixtureLLM())
    _, policy_report = await policy_agent.run(
        ARGS.question, policy_context=context
    )
    return evidence, clauses, evidence_report, policy_report


async def test_evidence_skill_alone_collects_only_bounded_reads_and_summarizes_quotes():
    gateway = DemoAssetFlow()
    evidence = await EvidenceAgent(gateway, None).collect(ARGS)
    assert {row.tool for row in evidence} <= {
        "get_audit_item", "get_asset", "get_allocation_history",
        "get_transfers", "get_maintenance_history", "get_activity",
    }
    assert all(len(row.record_hash) == 64 for row in evidence)
    report = await EvidenceAgent(gateway, FixtureLLM()).summarize(evidence)
    assert report.facts and all(f.evidence_id in {e.id for e in evidence} for f in report.facts)


async def test_policy_skill_alone_applies_scope_date_and_returns_only_active_clauses():
    clauses, report = await PolicyAgent(DemoRetrieval(), FixtureLLM()).run(
        ARGS.question,
        policy_context={"department": "finance", "jurisdiction": "IN-RJ", "audit_date": "2026-01-01"},
    )
    assert clauses and all(c.active for c in clauses)
    assert report.refs and all(r.clause_id in {c.id for c in clauses} for r in report.refs)
    with pytest.raises(RoleRefusal, match="department, jurisdiction, and audit date"):
        await PolicyAgent(DemoRetrieval(), FixtureLLM()).run(ARGS.question)


async def test_discrepancy_analysis_role_alone_labels_and_validates_references():
    evidence, clauses, evidence_report, policy_report = await source_bundle()
    role = DiscrepancyAnalyst(FixtureLLM())
    analysis = await role.run(evidence_report, policy_report, evidence, clauses)
    assert analysis.statements
    assert {s.kind for s in analysis.statements} == {"fact", "inference"}
    assert not hasattr(role, "gateway") and not hasattr(role, "retrieval")
    with pytest.raises(RoleRefusal, match="requires evidence facts"):
        await role.run(EvidenceReport(facts=[], summary=""), policy_report, evidence, clauses)


async def test_adjudicator_role_alone_has_no_tools_and_checks_claim_citations():
    evidence, clauses, evidence_report, policy_report = await source_bundle()
    role = Adjudicator(FixtureLLM())
    finding = await role.run(evidence_report, policy_report, evidence, clauses)
    assert finding.claims and finding.claims[0].support_status == "citation_verified"
    assert not hasattr(role, "gateway") and not hasattr(role, "retrieval")


async def test_review_packet_role_alone_cannot_write_and_lists_unresolved_questions():
    evidence, clauses, evidence_report, policy_report = await source_bundle()
    analysis = await DiscrepancyAnalyst(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )
    finding = await Adjudicator(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )
    role = ReviewPacketAgent(FixtureLLM())
    questions = ["Confirm physical presence and identity."]
    packet = await role.run(evidence, finding, analysis, questions)
    assert packet.unresolved_questions == questions
    assert set(packet.evidence_ids) <= {e.id for e in evidence}
    assert not hasattr(role, "gateway") and not hasattr(role, "apply")
    with pytest.raises(RoleRefusal, match="requires evidence"):
        await role.run([], finding, analysis, questions)


async def test_single_agent_role_remains_one_model_generation_by_default():
    class CountingFixture(FixtureLLM):
        def __init__(self):
            self.calls = 0

        async def generate(self, *args):
            self.calls += 1
            return await super().generate(*args)

    llm = CountingFixture()
    result = await investigate_single(ARGS, DemoAssetFlow(), DemoRetrieval(), llm)
    assert result["finding"]["refused"] is False
    assert llm.calls == 1


async def test_claim_verifier_role_marks_unsupported_and_verified_claims():
    evidence, clauses, evidence_report, policy_report = await source_bundle()
    finding = await Adjudicator(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )
    original = finding.model_copy(
        update={
            "claims": [
                Claim(
                    text="Fabricated quote.",
                    citations=[
                        Citation(source_type="evidence", source_id=evidence[0].id, quote="not in record")
                    ],
                ),
                Claim(
                    text="Unknown source.",
                    citations=[
                        Citation(source_type="policy", source_id="P404", quote=clauses[0].text)
                    ],
                ),
                Claim(text="No citation at all.", citations=[]),
                finding.claims[0].model_copy(
                    update={"support_status": "unsupported", "support_reasons": []}
                ),
            ]
        }
    )
    verifier = ClaimVerifier()
    report = verifier.check(original, evidence, clauses)
    assert isinstance(report, VerificationReport)
    assert [c.support_status for c in report.claims] == [
        "unsupported",
        "unsupported",
        "unsupported",
        "citation_verified",
    ]
    assert "quote_not_verbatim" in report.claims[0].support_reasons
    assert "unknown_policy_id" in report.claims[1].support_reasons
    assert report.claims[2].support_reasons == []

    checked = verifier.run(original, evidence, clauses)
    assert checked.claims[0].support_status == "unsupported"
    assert checked.claims[1].support_status == "unsupported"
    assert checked.claims[2].support_status == "unsupported"
    assert checked.claims[3].support_status == "citation_verified"
    # Input is not mutated; the role returns a new checked finding.
    assert original.claims[3].support_status == "unsupported"


async def test_claim_verifier_role_has_no_tools_writes_or_extra_fields():
    evidence, clauses, evidence_report, policy_report = await source_bundle()
    finding = await Adjudicator(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )
    verifier = ClaimVerifier()
    assert verifier.output_schema is VerificationReport
    assert not hasattr(verifier, "gateway")
    assert not hasattr(verifier, "retrieval")
    assert not hasattr(verifier, "llm")
    assert not hasattr(verifier, "apply")
    assert not hasattr(verifier, "tool")
    with pytest.raises(ValueError, match="claim-level citations"):
        ClaimVerifier().run(
            finding.model_copy(update={"refused": False, "claims": []}),
            evidence,
            clauses,
        )
    with pytest.raises(ValidationError):
        ClaimVerification(
            claim_index=0,
            support_status="unsupported",
            support_reasons=[],
            write_allowed=True,
        )


async def test_multi_agent_pipeline_runs_all_five_roles_and_returns_review_packet():
    class CountingFixture(FixtureLLM):
        def __init__(self):
            self.roles = []

        async def generate(self, role, payload, schema):
            self.roles.append(role)
            return await super().generate(role, payload, schema)

    llm = CountingFixture()
    result = await investigate(
        ARGS.model_copy(update={"question": "missing asset transfer custody"}),
        DemoAssetFlow(),
        DemoRetrieval(),
        llm,
    )
    assert result["finding"]["refused"] is False
    assert "AWAITING_REVIEW" in result["states"]
    assert result["review_packet"] is not None
    assert len(result["discrepancy_analysis"]["statements"]) >= 2
    assert len(llm.roles) == 5
    assert len({role.split(":")[0] for role in llm.roles}) == 5


async def test_review_packet_rejects_unknown_source_ids():
    class InventedPacket:
        async def generate(self, role, payload, schema):
            return ReviewPacket(
                summary="invented",
                key_findings=[],
                unresolved_questions=[],
                evidence_ids=["E404"],
                clause_ids=[],
            )

    evidence, clauses, evidence_report, policy_report = await source_bundle()
    analysis = await DiscrepancyAnalyst(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )
    finding = await Adjudicator(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )
    with pytest.raises(ValueError, match="unknown evidence"):
        await ReviewPacketAgent(InventedPacket()).run(evidence, finding, analysis, [])


async def test_review_packet_retries_once_when_clause_id_is_unknown():
    evidence, clauses, evidence_report, policy_report = await source_bundle()
    analysis = await DiscrepancyAnalyst(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )
    finding = await Adjudicator(FixtureLLM()).run(
        evidence_report, policy_report, evidence, clauses
    )

    class WrongClauseThenValid:
        def __init__(self):
            self.calls = 0

        async def generate(self, role, payload, schema):
            self.calls += 1
            allowed_clauses = payload["allowed_clause_ids"]
            clause_ids = ["POL-HALLUCINATED"] if self.calls == 1 else allowed_clauses
            assert "allowed_clause_ids" in payload
            return ReviewPacket(
                summary="summary",
                key_findings=[],
                unresolved_questions=[],
                evidence_ids=payload["allowed_evidence_ids"][:1],
                clause_ids=clause_ids,
            )

    llm = WrongClauseThenValid()
    packet = await ReviewPacketAgent(llm).run(evidence, finding, analysis, [])
    assert llm.calls == 2
    assert set(packet.clause_ids) <= {ref.clause_id for ref in finding.policy_refs}
