"""Capability-separated investigation pipeline with deterministic pre-model gates."""

import asyncio
import json
import re
from collections import defaultdict

from .assetflow import digest, project
from .models import (
    AnalysisStatement,
    Citation,
    Claim,
    ClaimVerification,
    DiscrepancyAnalysis,
    Evidence,
    EvidenceReport,
    Fact,
    Finding,
    PolicyRef,
    PolicyReport,
    ReviewPacket,
    VerificationReport,
)
from .retrieval import filter_applicable_clauses


REQUIRED_EVIDENCE_FIELDS = {
    "result", "status", "condition", "assetTag", "updatedAt", "auditedAt",
    "allocatedAt", "returnedAt", "requestedAt", "completedAt", "action",
}
CONFLICT_FIELDS = {"result", "status", "condition", "assetId", "locationCode"}

GROUNDED_FINDING_RULES = (
    "Grounded finding rules: if refused=false, category must not be insufficient_evidence, result must be non-null "
    "(VERIFIED, MISSING or DAMAGED), and evidence_ids, policy_refs and claims must be non-empty; clean requires VERIFIED, "
    "missing requires MISSING, damaged requires DAMAGED. For transferred, maintenance, disposed, duplicate_tag or uncertain "
    "cases, preserve the recorded observation as result only when it is one of those marks, cite evidence and policy, and "
    "recommend human verification. When the audit item record result is VERIFIED and other records do not contradict it "
    "(ALLOCATED status, an ACTIVE allocation, empty transfer history or omitted notes are not contradictions), set "
    "refused=false, category=clean, result=VERIFIED and recommend human confirmation of physical presence; do not refuse "
    "only because raw physical-observation proof is absent from the records. Use refusal_reason=conflicting_evidence only "
    "when records contain conflicting values for the same record ID. If evidence cannot support a mark or is contradictory, "
    "set refused=true, category=insufficient_evidence, result=null with a structured refusal_reason."
)

DISCREPANCY_ANALYST_RULES = (
    "Discrepancy analysis: compare only supplied facts and policy. Label each statement fact or inference; every fact must "
    "cite evidence IDs, every inference must cite evidence and clause IDs. Every statement must include at least one "
    "evidence ID in evidence_ids; never return an empty evidence_ids list, and omit any statement with no evidence ID. "
    "Do not decide or apply an audit mark."
)


def _source_text(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


_WS = re.compile(r"\s+")
_JSON_KEY = re.compile(r'(^|[,{\[\s])"?([A-Za-z_][A-Za-z0-9_]*)"?\s*:')


def _normalize_ws(text):
    return _WS.sub(" ", text).strip()


def quote_matches_policy(quote, text):
    """Policy quotes must match the clause text, allowing only whitespace changes."""
    if not isinstance(quote, str) or not quote.strip():
        return False
    return quote in text or _normalize_ws(quote) in _normalize_ws(text)


def _quote_json_candidates(quote):
    q = quote.strip()
    if not q:
        return []
    candidates = [q]
    if ":" in q and not q.startswith(("{", "[")):
        candidates.append("{" + q + "}")
    for candidate in list(candidates):
        repaired = _JSON_KEY.sub(r'\1"\2":', candidate)
        if repaired != candidate:
            candidates.append(repaired)
    for candidate in list(candidates):
        if ":" in candidate and not candidate.startswith(("{", "[")):
            wrapped = "{" + candidate + "}"
            if wrapped not in candidates:
                candidates.append(wrapped)
    return candidates


def _is_json_subset(quoted, source):
    """True when every quoted field/value exists in source at the same key path."""
    if isinstance(quoted, dict):
        if not isinstance(source, dict):
            return False
        return all(
            isinstance(key, str)
            and key in source
            and _is_json_subset(value, source[key])
            for key, value in quoted.items()
        )
    if isinstance(quoted, list):
        if not isinstance(source, list):
            return False
        if not quoted:
            return not source
        if len(quoted) > len(source):
            return False
        used = set()

        def match(index):
            if index == len(quoted):
                return True
            for source_index, item in enumerate(source):
                if source_index in used:
                    continue
                if _is_json_subset(quoted[index], item):
                    used.add(source_index)
                    if match(index + 1):
                        return True
                    used.remove(source_index)
            return False

        return match(0)
    if isinstance(quoted, bool) or isinstance(source, bool):
        return type(quoted) is type(source) and quoted == source
    if isinstance(quoted, (int, float)) and isinstance(source, (int, float)):
        return quoted == source
    if isinstance(quoted, str) and isinstance(source, str):
        return quoted == source
    return quoted is None and source is None


def _nested_json_subset(quoted, source):
    """True when quoted is a JSON subset of source or of a nested item in source.

    Models often quote one list item without its enclosing list wrapper, such as
    an allocation object inside {"items": [...]}. The quote must still match the
    same fields and values of one real nested object.
    """
    if _is_json_subset(quoted, source):
        return True
    if isinstance(source, dict):
        return any(_nested_json_subset(quoted, value) for value in source.values())
    if isinstance(source, list):
        return any(_nested_json_subset(quoted, item) for item in source)
    return False


def quote_matches_evidence(quote, data):
    """Check a model quote against fetched record data.

    Accepts an exact substring, whitespace-normalized match, the same JSON
    fields/values in another key order (Gemini often reorders object keys), or
    one nested object copied without its list wrapper. Fabricated values and
    wrong field/value pairings still fail.
    """
    if not isinstance(quote, str) or not quote.strip():
        return False
    source_text = _source_text(data)
    if quote in source_text or _normalize_ws(quote) in _normalize_ws(source_text):
        return True
    for candidate in _quote_json_candidates(quote):
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, (dict, list)) and _nested_json_subset(parsed, data):
            return True
    return False


def _has_material_evidence(evidence):
    def visit(value):
        if isinstance(value, dict):
            return any(
                (key in REQUIRED_EVIDENCE_FIELDS and item not in (None, "", [], {}))
                or visit(item)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(visit(item) for item in value)
        return False

    return any(visit(item.data) for item in evidence)


def conflicting_facts(evidence):
    """Return deterministic conflicts where the same record ID disagrees."""
    observed = defaultdict(set)

    def visit(value):
        if isinstance(value, dict):
            record_id = value.get("id") or value.get("entityId")
            if record_id is not None:
                for key in CONFLICT_FIELDS:
                    scalar = value.get(key)
                    if isinstance(scalar, (str, int, float, bool)):
                        observed[(str(record_id), key)].add(str(scalar))
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    for item in evidence:
        visit(item.data)
    return [
        {"record_id": record_id, "field": field, "values": sorted(values)}
        for (record_id, field), values in sorted(observed.items())
        if len(values) > 1
    ]


class EvidenceAgent:
    """Has bounded read-only MCP access, no policy retriever."""

    def __init__(self, gateway, llm):
        self.gateway, self.llm = gateway, llm

    async def collect(self, args):
        evidence = []

        async def read(tool):
            raw = await self.gateway.tool(tool, args)
            data = project(raw, tool)
            row = Evidence(
                id=f"E{len(evidence) + 1}",
                tool=tool,
                data=data,
                record_hash=digest(data),
            )
            evidence.append(row)
            return data

        await read("get_audit_item")
        asset = await read("get_asset")
        await read("get_allocation_history")
        if asset.get("status") == "ALLOCATED":
            await read("get_transfers")
        if asset.get("status") == "UNDER_MAINTENANCE" or asset.get("condition") == "DAMAGED":
            await read("get_maintenance_history")
        await read("get_activity")
        return evidence

    async def summarize(self, evidence):
        byid = {e.id: e.data for e in evidence}
        prompt = "Evidence agent: extract only verbatim facts from the allow-listed records"
        rejected = []
        for attempt in range(2):
            report = await self.llm.generate(
                prompt
                + (
                    ""
                    if attempt == 0
                    else " Your previous response had quotes that did not match the cited record: "
                    + "; ".join(rejected)[:600]
                    + ". Replace them with exact field values or JSON fragments copied from the cited record."
                ),
                [e.model_dump() for e in evidence],
                EvidenceReport,
            )
            invalid = [
                fact
                for fact in report.facts
                if fact.evidence_id not in byid
                or not quote_matches_evidence(fact.quote, byid[fact.evidence_id])
            ]
            if not invalid:
                return report
            if attempt == 1:
                raise ValueError("Evidence quote is not in fetched record")
            rejected = [
                f"{fact.evidence_id}={fact.quote[:160]!r}" for fact in invalid[:4]
            ]
        raise ValueError("Evidence quote is not in fetched record")

    async def run(self, args):
        evidence = await self.collect(args)
        report = await self.summarize(evidence)
        return evidence, report


def policy_context_from_evidence(evidence):
    item = next((row.data for row in evidence if row.tool == "get_audit_item"), {})
    return {
        "department": item.get("department"),
        "jurisdiction": item.get("jurisdiction"),
        "audit_date": item.get("auditDate") or item.get("auditedAt"),
    }


async def search_applicable_policies(retrieval, query, policy_context):
    if hasattr(retrieval, "search_with_diagnostics"):
        hits, diagnostics = await retrieval.search_with_diagnostics(
            query, policy_context=policy_context
        )
    else:
        try:
            hits = await retrieval.search(query, policy_context=policy_context)
        except TypeError:
            hits = await retrieval.search(query)
        hits, diagnostics = filter_applicable_clauses(hits, policy_context)
    # Defense in depth for custom/test retrievers: independently enforce scope.
    checked, extra = filter_applicable_clauses(hits, policy_context)
    diagnostics = {
        **diagnostics,
        "excluded": diagnostics.get("excluded", []) + extra.get("excluded", []),
        "missing_context_fields": sorted(set(
            diagnostics.get("missing_context_fields", []) + extra.get("missing_context_fields", [])
        )),
    }
    return checked, diagnostics


class PolicyAgent:
    """Has retrieval, no AssetFlow/MCP gateway."""

    def __init__(self, retrieval, llm):
        self.retrieval, self.llm = retrieval, llm

    async def retrieve(self, query, threshold, policy_context):
        hits, diagnostics = await search_applicable_policies(
            self.retrieval, query, policy_context
        )
        return [c for c in hits if c.active and c.relevance >= threshold], diagnostics

    async def summarize(self, clauses):
        report = await self.llm.generate(
            "Policy agent: select governing clauses; do not infer asset facts",
            [c.model_dump() for c in clauses],
            PolicyReport,
        )
        byid = {c.id: c for c in clauses}
        for ref in report.refs:
            if ref.clause_id not in byid or not quote_matches_policy(
                ref.quote, byid[ref.clause_id].text
            ):
                raise ValueError("Policy quote is not in retrieved clause")
        return report

    async def run(self, query, threshold=0.0, policy_context=None):
        clauses, diagnostics = await self.retrieve(query, threshold, policy_context)
        if diagnostics.get("missing_context_fields"):
            raise RoleRefusal("Policy research requires department, jurisdiction, and audit date")
        if not clauses:
            raise RoleRefusal("Policy research found no applicable clause above threshold")
        report = await self.summarize(clauses)
        return clauses, report


class Adjudicator:
    """No tools and no retrieval; accepts structured reports only."""

    def __init__(self, llm):
        self.llm = llm

    async def run(self, evidence, policy, evidence_sources, clauses):
        finding = await self.llm.generate(
            "Adjudicator: propose a finding with per-claim evidence and policy citations, or refuse. Never apply it. "
            + GROUNDED_FINDING_RULES,
            {
                "evidence_report": evidence.model_dump(),
                "policy_report": policy.model_dump(),
            },
            Finding,
        )
        known_e = {x.evidence_id for x in evidence.facts}
        if not set(finding.evidence_ids) <= known_e:
            raise ValueError("Unfetched evidence citation")
        known_p_ids = {x.clause_id for x in policy.refs}
        clause_text = {c.id: c.text for c in clauses}
        if any(
            r.clause_id not in known_p_ids
            or r.clause_id not in clause_text
            or not quote_matches_policy(r.quote, clause_text[r.clause_id])
            for r in finding.policy_refs
        ):
            raise ValueError("Unretrieved policy citation")
        return ClaimVerifier().run(finding, evidence_sources, clauses)


class RoleRefusal(ValueError):
    """A bounded role declined because required grounded inputs are absent."""


class DiscrepancyAnalyst:
    """Compares structured evidence and policy; has no tools or retrieval."""

    def __init__(self, llm):
        self.llm = llm

    async def run(self, evidence_report, policy_report, evidence_sources, clauses):
        if not evidence_report.facts:
            raise RoleRefusal("Discrepancy analysis requires evidence facts")
        if not policy_report.refs or not clauses:
            raise RoleRefusal("Discrepancy analysis requires applicable policy clauses")
        analysis = await self.llm.generate(
            DISCREPANCY_ANALYST_RULES,
            {
                "evidence_report": evidence_report.model_dump(),
                "policy_report": policy_report.model_dump(),
            },
            DiscrepancyAnalysis,
        )
        evidence_ids = {row.id for row in evidence_sources}
        clause_ids = {row.id for row in clauses}
        for statement in analysis.statements:
            if not set(statement.evidence_ids) <= evidence_ids:
                raise ValueError("Discrepancy analysis cited unknown evidence")
            if not set(statement.clause_ids) <= clause_ids:
                raise ValueError("Discrepancy analysis cited unknown policy clause")
        return analysis


class ReviewPacketAgent:
    """Summarizes a grounded proposal; it has no tool or approval capability."""

    def __init__(self, llm):
        self.llm = llm

    async def run(self, evidence, finding, analysis, unresolved_questions):
        if not evidence and not finding.refused:
            raise RoleRefusal("Review packet requires evidence or a structured refusal")
        allowed_evidence = [row.id for row in evidence]
        allowed_clauses = sorted({ref.clause_id for ref in finding.policy_refs})
        payload = {
            "evidence": [row.model_dump() for row in evidence],
            "finding": finding.model_dump(),
            "analysis": analysis.model_dump(),
            "unresolved_questions": unresolved_questions,
            "allowed_evidence_ids": allowed_evidence,
            "allowed_clause_ids": allowed_clauses,
        }
        prompt = (
            "Review packet: prepare a concise human-review summary only. Preserve uncertainty and unresolved questions. "
            "Never approve, reject, or apply a decision. Cite only evidence_ids from allowed_evidence_ids and clause_ids "
            "from allowed_clause_ids; never invent a source ID."
        )
        for attempt in range(2):
            packet = await self.llm.generate(
                prompt
                + (
                    ""
                    if attempt == 0
                    else " Your previous response cited an unknown source ID. Use only the allowed IDs."
                ),
                payload,
                ReviewPacket,
            )
            unknown_evidence = not set(packet.evidence_ids) <= set(allowed_evidence)
            unknown_clause = not set(packet.clause_ids) <= set(allowed_clauses)
            if not unknown_evidence and not unknown_clause:
                return packet
            if attempt == 1:
                if unknown_evidence:
                    raise ValueError("Review packet cited unknown evidence")
                raise ValueError("Review packet cited unknown policy clause")


class ClaimVerifier:
    """Checks each claim citation against supplied sources; no tools or writes.

    Deterministic: it does not call a model, cannot fetch anything, and
    returns a strict VerificationReport. Verification proves provenance only,
    not logical support of the claim text.
    """

    def __init__(self):
        self.output_schema = VerificationReport

    def check(self, finding, evidence_sources, clauses):
        evidence_by_id = {x.id: x.data for x in evidence_sources}
        clause_by_id = {x.id: x.text for x in clauses}
        checks = []
        for index, claim in enumerate(finding.claims):
            reasons = []
            for citation in claim.citations:
                if citation.source_type == "evidence":
                    source = evidence_by_id.get(citation.source_id)
                    matches = source is not None and quote_matches_evidence(
                        citation.quote, source
                    )
                else:
                    source = clause_by_id.get(citation.source_id)
                    matches = source is not None and quote_matches_policy(
                        citation.quote, source
                    )
                if source is None:
                    reasons.append(f"unknown_{citation.source_type}_id")
                elif not matches:
                    reasons.append("quote_not_verbatim")
            status = "citation_verified" if claim.citations and not reasons else "unsupported"
            checks.append(
                ClaimVerification(
                    claim_index=index,
                    support_status=status,
                    support_reasons=reasons,
                )
            )
        if not checks and not finding.refused:
            raise ValueError("Non-refused finding requires claim-level citations")
        return VerificationReport(claims=checks)

    def run(self, finding, evidence_sources, clauses):
        report = self.check(finding, evidence_sources, clauses)
        checked = [
            claim.model_copy(
                update={
                    "support_status": check.support_status,
                    "support_reasons": check.support_reasons,
                }
            )
            for claim, check in zip(finding.claims, report.claims, strict=True)
        ]
        return finding.model_copy(update={"claims": checked})


def verify_claims(finding, evidence_sources, clauses):
    """Compatibility wrapper around the bounded ClaimVerifier role."""
    return ClaimVerifier().run(finding, evidence_sources, clauses)


def _refusal(reason, evidence, clauses, conflicts=None, retrieval_diagnostics=None):
    finding = Finding(
        category="insufficient_evidence",
        result=None,
        cause={
            "empty_evidence": "No material audit evidence was available.",
            "low_relevance": "No policy clause met the configured relevance threshold.",
            "conflicting_evidence": "The collected records contain conflicting values for the same record.",
            "missing_policy_context": "Applicable policy context is missing; department, jurisdiction, and audit date must be available.",
        }[reason],
        evidence_ids=[],
        policy_refs=[],
        claims=[],
        confidence=0,
        recommended_action="Resolve the evidence gap or conflict, then run the investigation again.",
        refused=True,
        refusal_reason=reason,
    )
    return {
        "states": ["CREATED", "COLLECTING", "REFUSED"],
        "finding": finding.model_dump(),
        "evidence": [e.model_dump() for e in evidence],
        "clauses": [c.model_dump() for c in clauses],
        "evidence_report": EvidenceReport(facts=[], summary="Not generated: pre-model refusal.").model_dump(),
        "policy_report": PolicyReport(refs=[], summary="Not generated: pre-model refusal.").model_dump(),
        "discrepancy_analysis": DiscrepancyAnalysis(statements=[]).model_dump(),
        "review_packet": None,
        "retrieval_diagnostics": retrieval_diagnostics or {},
        "conflicts": conflicts or [],
    }


async def _preflight(args, gateway, retrieval, relevance_threshold):
    evidence = await EvidenceAgent(gateway, None).collect(args)
    policy_context = policy_context_from_evidence(evidence)
    raw_clauses, diagnostics = await search_applicable_policies(
        retrieval, args.question, policy_context
    )
    clauses = [c for c in raw_clauses if c.active and c.relevance >= relevance_threshold]
    if not _has_material_evidence(evidence):
        refusal = _refusal("empty_evidence", evidence, clauses, retrieval_diagnostics=diagnostics)
        return evidence, raw_clauses, clauses, diagnostics, refusal
    if diagnostics.get("missing_context_fields"):
        refusal = _refusal("missing_policy_context", evidence, clauses, retrieval_diagnostics=diagnostics)
        return evidence, raw_clauses, clauses, diagnostics, refusal
    if not clauses:
        refusal = _refusal("low_relevance", evidence, raw_clauses, retrieval_diagnostics=diagnostics)
        return evidence, raw_clauses, clauses, diagnostics, refusal
    conflicts = conflicting_facts(evidence)
    if conflicts:
        refusal = _refusal(
            "conflicting_evidence", evidence, clauses, conflicts, diagnostics
        )
        return evidence, raw_clauses, clauses, diagnostics, refusal
    return evidence, raw_clauses, clauses, diagnostics, None


async def investigate(args, gateway, retrieval, llm, seconds=90, relevance_threshold=0.45):
    async with asyncio.timeout(seconds):
        evidence, raw_clauses, clauses, diagnostics, refused = await _preflight(
            args, gateway, retrieval, relevance_threshold
        )
        if refused:
            return refused
        (er, pr) = await asyncio.gather(
            EvidenceAgent(gateway, llm).summarize(evidence),
            PolicyAgent(retrieval, llm).summarize(clauses),
        )
        analysis = await DiscrepancyAnalyst(llm).run(er, pr, evidence, clauses)
        finding = await Adjudicator(llm).run(er, pr, evidence, clauses)
        unresolved = [
            "Confirm physical presence and identity with an authorized auditor.",
            "Resolve any remaining discrepancy before applying the proposed mark.",
        ] if not finding.refused else [finding.recommended_action]
        packet = await ReviewPacketAgent(llm).run(evidence, finding, analysis, unresolved)
        return {
            "states": ["CREATED", "COLLECTING", "ADJUDICATING", "REFUSED" if finding.refused else "AWAITING_REVIEW"],
            "finding": finding.model_dump(),
            "evidence": [e.model_dump() for e in evidence],
            "clauses": [c.model_dump() for c in clauses],
            "evidence_report": er.model_dump(),
            "policy_report": pr.model_dump(),
            "discrepancy_analysis": analysis.model_dump(),
            "review_packet": packet.model_dump(),
            "retrieval_diagnostics": diagnostics,
            "conflicts": [],
        }


async def investigate_single(args, gateway, retrieval, llm, seconds=90, relevance_threshold=0.45):
    """One-generation baseline with exactly the same deterministic preflight."""
    async with asyncio.timeout(seconds):
        evidence, raw_clauses, clauses, diagnostics, refused = await _preflight(
            args, gateway, retrieval, relevance_threshold
        )
        if refused:
            return refused
        evidence_report = EvidenceReport(
            facts=[
                Fact(evidence_id=e.id, quote=_source_text(e.data)[:1800])
                for e in evidence if e.data
            ],
            summary="Mechanical allow-listed record projection; no separate agent call.",
        )
        policy_report = PolicyReport(
            refs=[PolicyRef(clause_id=c.id, quote=c.text) for c in clauses],
            summary="Retrieved clauses supplied directly to the single-agent baseline.",
        )
        finding = await llm.generate(
            "Single-agent baseline: inspect only these allow-listed records and active clauses. Return claim-level citations or refuse. "
            + GROUNDED_FINDING_RULES,
            {
                "records": [e.model_dump() for e in evidence],
                "clauses": [c.model_dump() for c in clauses],
                "evidence_report": evidence_report.model_dump(),
                "policy_report": policy_report.model_dump(),
            },
            Finding,
        )
        if not set(finding.evidence_ids) <= {e.id for e in evidence}:
            raise ValueError("Unfetched evidence citation")
        clause_by_id = {c.id: c for c in clauses}
        if any(
            r.clause_id not in clause_by_id
            or not quote_matches_policy(r.quote, clause_by_id[r.clause_id].text)
            for r in finding.policy_refs
        ):
            raise ValueError("Unretrieved policy citation")
        finding = ClaimVerifier().run(finding, evidence, clauses)
        return {
            "states": ["CREATED", "COLLECTING", "ADJUDICATING", "REFUSED" if finding.refused else "AWAITING_REVIEW"],
            "finding": finding.model_dump(),
            "evidence": [e.model_dump() for e in evidence],
            "clauses": [c.model_dump() for c in clauses],
            "evidence_report": evidence_report.model_dump(),
            "policy_report": policy_report.model_dump(),
            "discrepancy_analysis": {"statements": []},
            "review_packet": None,
            "retrieval_diagnostics": diagnostics,
            "conflicts": [],
        }


class FixtureLLM:
    """Deterministic plumbing fixture only; not an accuracy or refusal model."""

    async def generate(self, role, payload, schema):
        if schema is EvidenceReport:
            return EvidenceReport(
                facts=[
                    Fact(evidence_id=e["id"], quote=_source_text(e["data"])[:1800])
                    for e in payload
                    if e["data"]
                ],
                summary="Synthetic, allow-listed record excerpts; human investigation required.",
            )
        if schema is PolicyReport:
            return PolicyReport(
                refs=[PolicyRef(clause_id=c["id"], quote=c["text"]) for c in payload[:2]],
                summary="Authored demonstration policies, not organizational authority.",
            )
        if schema is DiscrepancyAnalysis:
            er, pr = payload["evidence_report"], payload["policy_report"]
            statements = [
                AnalysisStatement(
                    statement=fact["quote"], kind="fact",
                    evidence_ids=[fact["evidence_id"]], clause_ids=[]
                ) for fact in er["facts"]
            ]
            if er["facts"] and pr["refs"]:
                statements.append(AnalysisStatement(
                    statement="The evidence should be reviewed under the retrieved policy; it does not establish a final physical outcome.",
                    kind="inference",
                    evidence_ids=[er["facts"][0]["evidence_id"]],
                    clause_ids=[pr["refs"][0]["clause_id"]],
                ))
            return DiscrepancyAnalysis(statements=statements)
        if schema is ReviewPacket:
            finding = payload["finding"]
            evidence = payload["evidence"]
            analysis = payload["analysis"]
            return ReviewPacket(
                summary=finding["cause"],
                key_findings=[row["statement"] for row in analysis["statements"][:8]],
                unresolved_questions=payload["unresolved_questions"],
                evidence_ids=[row["id"] for row in evidence],
                clause_ids=[row["clause_id"] for row in finding["policy_refs"]],
            )
        er, pr = payload["evidence_report"], payload["policy_report"]
        if not pr["refs"] or not er["facts"]:
            return Finding(
                category="insufficient_evidence",
                result=None,
                cause="No grounded context.",
                evidence_ids=[],
                policy_refs=[],
                claims=[],
                confidence=0,
                recommended_action="Ask a human auditor.",
                refused=True,
                refusal_reason="low_relevance",
            )
        first_fact = er["facts"][0]
        first_policy = pr["refs"][0]
        claim = Claim(
            text="The audit record and policy require a human custody review.",
            citations=[
                Citation(source_type="evidence", source_id=first_fact["evidence_id"], quote=first_fact["quote"]),
                Citation(source_type="policy", source_id=first_policy["clause_id"], quote=first_policy["quote"]),
            ],
        )
        return Finding(
            category="transferred",
            result="MISSING",
            cause="SYNTHETIC DEMO: transfer history warrants human investigation; preserve the existing observation.",
            evidence_ids=[f["evidence_id"] for f in er["facts"]],
            policy_refs=[PolicyRef(**r) for r in pr["refs"]],
            claims=[claim],
            confidence=0.5,
            recommended_action="Contact the receiving custodian; do not infer physical presence from a transfer.",
            refused=False,
        )
