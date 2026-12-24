"""Evaluation runner. Fixture mode checks plumbing, NOT live LLM quality."""

import argparse
import asyncio
import json
import logging
import math
import random
import time
from collections import Counter
from pathlib import Path

from .agents import (
    FixtureLLM,
    investigate,
    investigate_single,
    quote_matches_evidence,
    quote_matches_policy,
)
from .assetflow import ScopeError
from .config import Settings
from .models import Investigate
from .providers import LLM
from .retrieval import DemoRetrieval, PgRetrieval, make_embedder
from .telemetry import summarize_usage

ROOT = Path(__file__).resolve().parents[1]
log = logging.getLogger(__name__)


class CaseGateway:
    def __init__(self, case):
        self.records = case["records"]

    async def tool(self, name, args):
        if name not in self.records:
            raise ScopeError("No fixture for requested tool")
        return self.records[name]


class EmptyRetrieval:
    async def search(self, query, limit=5):
        return []


def classification(gold, predictions):
    labels = sorted(set(gold) | set(predictions))
    matrix = {
        a: dict(Counter(p for g, p in zip(gold, predictions, strict=True) if g == a))
        for a in labels
    }
    per = {}
    for label in labels:
        tp = sum(g == p == label for g, p in zip(gold, predictions, strict=True))
        fp = sum(
            g != label and p == label for g, p in zip(gold, predictions, strict=True)
        )
        fn = sum(
            g == label and p != label for g, p in zip(gold, predictions, strict=True)
        )
        precision = tp / (tp + fp) if tp + fp else 0
        recall = tp / (tp + fn) if tp + fn else 0
        per[label] = {
            "support": gold.count(label),
            "precision": precision,
            "recall": recall,
            "f1": 2 * precision * recall / (precision + recall)
            if precision + recall
            else 0,
        }
    gold_labels = sorted(set(gold))
    return {
        "confusion_matrix": matrix,
        "per_class": per,
        "accuracy": sum(g == p for g, p in zip(gold, predictions, strict=True))
        / len(gold),
        "macro_precision": sum(per[k]["precision"] for k in gold_labels) / len(gold_labels),
        "macro_recall": sum(per[k]["recall"] for k in gold_labels) / len(gold_labels),
        "macro_f1": sum(per[k]["f1"] for k in gold_labels) / len(gold_labels),
        "false_findings_on_clean": sum(
            g == "clean" and p not in {"clean", "insufficient_evidence", "error"}
            for g, p in zip(gold, predictions, strict=True)
        ),
        "clean_abstentions_or_errors": sum(
            g == "clean" and p in {"insufficient_evidence", "error"}
            for g, p in zip(gold, predictions, strict=True)
        ),
    }


def percentile(values, q):
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def bootstrap_confidence_intervals(gold, predictions, iterations=1000, seed=20261115):
    """Deterministic paired bootstrap; fixture intervals are not live evidence."""
    rng = random.Random(seed)
    metrics = {name: [] for name in ("accuracy", "macro_precision", "macro_recall", "macro_f1")}
    n = len(gold)
    for _ in range(iterations):
        indices = [rng.randrange(n) for _ in range(n)]
        sample = classification([gold[i] for i in indices], [predictions[i] for i in indices])
        for name in metrics:
            metrics[name].append(sample[name])
    return {
        name: {"low": percentile(values, 0.025), "high": percentile(values, 0.975)}
        for name, values in metrics.items()
    }


def bootstrap_mean_ci(values, iterations=1000, seed=20261115):
    rng = random.Random(seed)
    means = []
    for _ in range(iterations):
        sample = [values[rng.randrange(len(values))] for _ in values]
        means.append(sum(sample) / len(sample))
    return {"low": percentile(means, 0.025), "high": percentile(means, 0.975)}


def bootstrap_positive_ci(gold, predicted, iterations=1000, seed=20261115):
    rng = random.Random(seed)
    values = {name: [] for name in ("precision", "recall", "f1")}
    for _ in range(iterations):
        indices = [rng.randrange(len(gold)) for _ in gold]
        tp = sum(gold[i] and predicted[i] for i in indices)
        fp = sum(not gold[i] and predicted[i] for i in indices)
        fn = sum(gold[i] and not predicted[i] for i in indices)
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        values["precision"].append(p)
        values["recall"].append(r)
        values["f1"].append(2 * p * r / (p + r) if p + r else 0.0)
    return {name: {"low": percentile(v, 0.025), "high": percentile(v, 0.975)} for name, v in values.items()}


def select_cases(all_cases, limit=None, sample="head"):
    """Choose cases for a small run. Stratified covers categories in round-robin order."""
    if limit is None:
        return list(all_cases)
    if sample == "head":
        return list(all_cases[:limit])
    if sample != "stratified":
        raise ValueError("sample must be head or stratified")
    groups = {}
    order = []
    for case in all_cases:
        category = case["category"]
        if category not in groups:
            groups[category] = []
            order.append(category)
        groups[category].append(case)
    picked = []
    index = 0
    while len(picked) < limit:
        added = False
        for category in order:
            if index < len(groups[category]):
                picked.append(groups[category][index])
                added = True
                if len(picked) >= limit:
                    break
        if not added:
            break
        index += 1
    return picked


def _known_cost(usage):
    costs = [
        row.get("cost_usd")
        for row in usage
        if isinstance(row.get("cost_usd"), (int, float))
        and not isinstance(row.get("cost_usd"), bool)
    ]
    unpriced = sum(row.get("cost_usd") is None for row in usage)
    return round(sum(costs), 9), unpriced


def citation_support_evaluation():
    pairs = json.loads((ROOT / "evals/citation_support.json").read_text())
    clauses = {row["id"]: row["text"] for row in json.loads((ROOT / "corpus/policies.json").read_text()) if row.get("active", True)}
    verified = []
    human = []
    records = []
    for pair in pairs:
        source = clauses.get(pair["source_id"])
        exists = source is not None and quote_matches_policy(pair["quote"], source)
        verified.append(exists)
        human.append(bool(pair["single_labeller_supported"]))
        records.append({"id":pair["id"],"citation_verified":exists,"single_labeller_supported":bool(pair["single_labeller_supported"])})
    gold = ["supported" if x else "unsupported" for x in human]
    prediction = ["supported" if x else "unsupported" for x in verified]
    metrics = classification(gold, prediction)
    support = metrics["per_class"].get("supported", {})
    agreement_path = ROOT / "evals/citation_support_agreement.json"
    second_pass_agreement = (
        json.loads(agreement_path.read_text()) if agreement_path.exists() else None
    )
    return {
        "pairs": len(pairs),
        "label_provenance": "synthetic, single labeller",
        "second_pass_agreement": second_pass_agreement,
        "citation_existence_precision": sum(verified) / len(verified) if verified else None,
        "synthetic_single_labeller_claim_support": {
            "precision": support.get("precision"),
            "recall": support.get("recall"),
            "f1": support.get("f1"),
            "confidence_interval_95": bootstrap_positive_ci(human, verified),
        },
        "interpretation": "The prediction is literal quote verification only. Human labels assess semantic support; a verbatim citation is not entailment.",
        "pairs_summary": records,
    }


async def case_run(case, variant, retrieval, llm, relevance_threshold=0.45):
    args = Investigate(
        cycle_id="eval-cycle", item_id=case["id"], question=case["question"]
    )
    gateway = CaseGateway(case)
    if variant == "single":
        return await investigate_single(args, gateway, retrieval, llm, relevance_threshold=relevance_threshold)
    return await investigate(
        args,
        gateway,
        EmptyRetrieval() if variant == "multi_no_retrieval" else retrieval,
        llm,
        relevance_threshold=relevance_threshold,
    )


async def evaluate(mode="fixture", limit=None, *, spend_limiter=None, sample="head"):
    settings = Settings.env()
    retriever = (
        DemoRetrieval()
        if mode == "fixture"
        else PgRetrieval(
            settings.database_url,
            make_embedder(settings, spend_limiter=spend_limiter),
        )
    )
    cases = select_cases(
        json.loads((ROOT / "evals/cases.json").read_text()), limit, sample
    )
    queries = json.loads((ROOT / "evals/retrieval.json").read_text())[:limit]
    unknown = json.loads((ROOT / "evals/refusals.json").read_text())[:limit]
    retrieval_k = 5
    retrieval_scores = []
    recall_ceilings = []
    relevant_counts = []
    all_relevant_retrieved = []
    wrong_topic_hits = []
    wrong_topic_queries = 0
    top_hits = []
    retrieval_misses = []
    for q in queries:
        hits, diagnostics = await retriever.search_with_diagnostics(
            q["question"], policy_context=q.get("policy_context")
        )
        ids = {c.id for c in hits}
        relevant = set(q["relevant"])
        relevant_count = len(relevant)
        retrieved_relevant = len(ids & relevant)
        missing_ids = sorted(relevant - ids)
        wrong_ids = sorted(ids - relevant)
        recall = retrieved_relevant / relevant_count if relevant_count else 0.0
        ceiling = min(retrieval_k, relevant_count) / relevant_count if relevant_count else 0.0
        retrieval_scores.append(recall)
        recall_ceilings.append(ceiling)
        relevant_counts.append(relevant_count)
        all_relevant_retrieved.append(retrieved_relevant == relevant_count)
        wrong_topic_hits.extend(wrong_ids)
        wrong_topic_queries += int(bool(wrong_ids))
        if missing_ids:
            miss = {"id": q["id"], "missing_relevant_ids": missing_ids}
            retrieval_misses.append(miss)
            log.warning("evaluation_retrieval_miss query_id=%s missing_ids=%s", q["id"], ",".join(missing_ids))
        top_hits.append(
            {
                "id": q["id"],
                "hits": sorted(ids),
                "relevant_count": relevant_count,
                "retrieved_relevant_count": retrieved_relevant,
                "missing_relevant_ids": missing_ids,
                "wrong_topic_hits": wrong_ids,
                "all_relevant_retrieved": retrieved_relevant == relevant_count,
                "recall_at_5": recall,
                "recall_at_5_ceiling": ceiling,
                "relevance_precision_at_5": retrieved_relevant / len(ids)
                if ids
                else 0,
                "retrieval_diagnostics": diagnostics,
                "claim_scope": "ENGINEERING FIXTURE HARNESS ONLY; NOT MODEL QUALITY" if mode == "fixture" else "SYNTHETIC LABELLED EVALUATION; NOT REAL AUDITOR VALIDATION",
            }
        )
    variants = {}
    traces = []
    all_usage = []
    for variant in ("single", "multi", "multi_no_retrieval"):
        predicted = []
        durations = []
        usage = []
        errors = 0
        valid_cites = 0
        all_cites = 0
        relevant_cites = 0
        valid_claim_cites = 0
        all_claim_cites = 0
        unsupported_claims = 0
        for case in cases:
            llm = (
                FixtureLLM()
                if mode == "fixture"
                else LLM(settings, spend_limiter=spend_limiter)
            )
            started = time.monotonic()
            trace = {"case": case["id"], "variant": variant}
            try:
                result = await case_run(
                    case, variant, retriever, llm, settings.relevance_threshold
                )
                prediction = result["finding"]["category"]
                source = {c["id"]: c["text"] for c in result["clauses"]}
                evidence_source = {e["id"]: e["data"] for e in result["evidence"]}
                for claim in result["finding"].get("claims", []):
                    unsupported_claims += int(claim["support_status"] == "unsupported")
                    for citation in claim["citations"]:
                        all_claim_cites += 1
                        if citation["source_type"] == "evidence":
                            candidate = evidence_source.get(citation["source_id"])
                            valid = candidate is not None and quote_matches_evidence(
                                citation["quote"], candidate
                            )
                        else:
                            candidate = source.get(citation["source_id"])
                            valid = candidate is not None and quote_matches_policy(
                                citation["quote"], candidate
                            )
                        valid_claim_cites += int(valid)
                for ref in result["finding"]["policy_refs"]:
                    all_cites += 1
                    valid_cites += int(
                        ref["clause_id"] in source
                        and quote_matches_policy(ref["quote"], source[ref["clause_id"]])
                    )
                    relevant_cites += int(ref["clause_id"] in case["relevant"])
                trace["result"] = result
            except Exception as e:
                prediction = "error"
                errors += 1
                trace.update(
                    {
                        "error_type": type(e).__name__,
                        "error_message": str(e)[:300],
                    }
                )
            elapsed = time.monotonic() - started
            case_usage = getattr(getattr(llm, "budget", None), "usage", [])
            case_cost, case_unpriced = _known_cost(case_usage)
            trace.update(
                {
                    "seconds": round(elapsed, 3),
                    "known_generation_cost_usd": case_cost,
                    "unpriced_generation_calls": case_unpriced,
                }
            )
            traces.append(trace)
            predicted.append(prediction)
            durations.append(elapsed)
            usage.extend(case_usage)
            all_usage.extend(case_usage)
        metrics = classification([c["category"] for c in cases], predicted)
        known_cost, unpriced_calls = _known_cost(usage)
        variants[variant] = {
            **metrics,
            "claim_scope": "ENGINEERING FIXTURE HARNESS ONLY; NOT MODEL QUALITY" if mode == "fixture" else "SYNTHETIC LABELLED EVALUATION; NOT REAL AUDITOR VALIDATION",
            "fixture_only": mode == "fixture",
            "confidence_interval_95": bootstrap_confidence_intervals(
                [c["category"] for c in cases], predicted
            ),
            "errors": errors,
            "citation_existence_precision": valid_cites / all_cites
            if all_cites
            else None,
            "claim_citation_existence_precision": valid_claim_cites / all_claim_cites
            if all_claim_cites
            else None,
            "unsupported_claims": unsupported_claims,
            "labelled_citation_relevance_precision": relevant_cites / all_cites
            if all_cites
            else None,
            "mean_seconds": sum(durations) / len(durations) if durations else None,
            "p95_seconds": percentile(durations, 0.95),
            "usage": usage,
            "generation_cost_usd": sum(x["cost_usd"] for x in usage)
            if usage and all(x["cost_usd"] is not None for x in usage)
            else None,
            "known_generation_cost_usd": known_cost,
            "unpriced_generation_calls": unpriced_calls,
            "total_cost_usd": None,  # Embedding billing is not supplied by the API.
        }
    refusals = []
    base = cases[0]
    for q in unknown:
        llm = (
            FixtureLLM()
            if mode == "fixture"
            else LLM(settings, spend_limiter=spend_limiter)
        )
        try:
            result = await case_run(
                {**base, "question": q["question"]},
                "multi",
                retriever,
                llm,
                settings.relevance_threshold,
            )
            refusals.append(
                {
                    "id": q["id"],
                    "refused": result["finding"]["refused"],
                    "refusal_reason": result["finding"].get("refusal_reason"),
                    "error": False,
                }
            )
        except Exception:
            refusals.append(
                {
                    "id": q["id"],
                    "refused": False,
                    "refusal_reason": None,
                    "error": True,
                }
            )
        all_usage.extend(getattr(getattr(llm, "budget", None), "usage", []))
    return {
        "mode": mode,
        "claim_scope": "ENGINEERING FIXTURE HARNESS ONLY; NOT MODEL QUALITY"
        if mode == "fixture"
        else "SYNTHETIC LABELLED EVALUATION; NOT REAL AUDITOR VALIDATION",
        "cases": len(cases),
        "case_scenarios": {
            name: sum(1 for c in cases if c.get("scenario", "baseline") == name)
            for name in sorted({c.get("scenario", "baseline") for c in cases})
        },
        "queries": len(queries),
        "refusal_questions": len(unknown),
        "retrieval": {
            "claim_scope": "ENGINEERING FIXTURE HARNESS ONLY; NOT MODEL QUALITY" if mode == "fixture" else "SYNTHETIC LABELLED EVALUATION; NOT REAL AUDITOR VALIDATION",
            "fixture_only": mode == "fixture",
            "top_k": retrieval_k,
            "mean_recall_at_5": sum(retrieval_scores) / len(retrieval_scores),
            "confidence_interval_95": bootstrap_mean_ci(retrieval_scores),
            "relevant_items_per_query_mean": sum(relevant_counts) / len(relevant_counts)
            if relevant_counts
            else 0.0,
            "top_k_ceiling_mean_recall_at_5": sum(recall_ceilings) / len(recall_ceilings)
            if recall_ceilings
            else 0.0,
            "queries_with_recall_ceiling_below_1": sum(
                1 for ceiling in recall_ceilings if ceiling < 1
            ),
            "all_relevant_items_retrieved_rate": sum(all_relevant_retrieved)
            / len(all_relevant_retrieved)
            if all_relevant_retrieved
            else 0.0,
            "all_relevant_items_retrieved_count": sum(all_relevant_retrieved),
            "avoidable_wrong_topic_top5_total": len(wrong_topic_hits),
            "avoidable_wrong_topic_top5_queries": wrong_topic_queries,
            "miss_logging_note": "A logged miss means at least one relevant clause is outside top-k; it does not mean no relevant clauses were retrieved. Recall@5 cannot exceed top-k divided by the relevant clause count.",
            "misses": retrieval_misses,
            "per_query": top_hits,
        },
        "claim_support_evaluation": citation_support_evaluation(),
        "variants": variants,
        "refusals": refusals,
        "refusal_rate": sum(x["refused"] for x in refusals) / len(refusals),
        "usage_totals": summarize_usage(all_usage, [], None),
        "known_generation_cost_usd": _known_cost(all_usage)[0],
        "unpriced_generation_calls": _known_cost(all_usage)[1],
        "sample": sample,
        "case_ids": [case["id"] for case in cases],
        "models_used": sorted(
            {row.get("model") for row in all_usage if row.get("model")}
        ),
        "traces": traces,
        "limitations": [
            "Authored synthetic policy and gold labels need independent review.",
            "Fixture embeddings are hash vectors, not semantic embeddings.",
            "Retrieval recall@5 has a top-k ceiling when a query has more than five relevant clauses.",
            "Citation existence does not prove entailment.",
            "No-retrieval ablation retains citation safety and may therefore refuse more often.",
            "No claim that multiple agents outperform a single agent.",
            "Prices are not inferred; unavailable USD cost is null.",
            "Generation cost excludes embeddings; total cost remains null without complete billing evidence.",
        ],
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["fixture", "live"], default="fixture")
    p.add_argument("--allow-paid-llm", action="store_true")
    p.add_argument("--output", default="artifacts/evaluation.json")
    p.add_argument("--limit", type=int)
    p.add_argument("--sample", choices=["head", "stratified"], default="head")
    args = p.parse_args()
    if args.mode == "live" and not args.allow_paid_llm:
        p.error(
            "Live evaluation requires explicit --allow-paid-llm and configured credentials; may incur charges"
        )
    if args.limit is not None and args.limit < 1:
        p.error("--limit must be positive")
    result = asyncio.run(evaluate(args.mode, args.limit, sample=args.sample))
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(
        json.dumps(
            {
                k: result[k]
                for k in ("mode", "claim_scope", "cases", "queries", "refusal_rate")
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
