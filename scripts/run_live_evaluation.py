"""Bounded synthetic live evaluation against the configured chat provider with a shared Redis cap.

This runs a small batch (default 5 cases per variant) of the existing synthetic
evaluation set against the configured live database/corpus. It is NOT real
auditor validation, and a single small batch is not a broad accuracy claim.
Requires explicit --allow-live-calls and a positive USD cap for this run.
"""

import argparse
import asyncio
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import check_live_readiness as readiness  # noqa: E402
from audit_copilot.config import Settings  # noqa: E402
from audit_copilot.evaluate import evaluate  # noqa: E402
from audit_copilot.limits import RedisLimits  # noqa: E402


def spend_key(prefix, day):
    return f"{prefix}:spend:{day}"


async def run(args):
    if not args.allow_live_calls:
        raise ValueError("Explicit --allow-live-calls is required")
    available = len(json.loads((ROOT / "evals/cases.json").read_text()))
    if not 1 <= args.limit <= available:
        raise ValueError(
            f"--limit must be between 1 and {available} (the synthetic case set)"
        )
    if not math.isfinite(args.max_spend_usd) or args.max_spend_usd <= 0:
        raise ValueError("--max-spend-usd must be a positive finite USD amount")

    # Force a per-run cap before loading the private env file. The loader uses
    # setdefault, so this value wins over a disabled (0) value in the file.
    os.environ["COPILOT_DAILY_SPEND_CAP_USD"] = str(args.max_spend_usd)
    if args.env_file:
        if not args.env_file.exists():
            raise ValueError("env file not found")
        readiness.load_env_file(args.env_file)

    s = Settings.env()
    if s.mode != "live":
        raise ValueError("COPILOT_MODE must be live")
    if s.provider not in {"gemini", "deepseek"}:
        raise ValueError(
            "This bounded runner only permits the Gemini or DeepSeek chat provider"
        )
    embedding_provider = s.embedding_provider or s.provider
    if embedding_provider != "gemini":
        raise ValueError("This bounded runner only permits Gemini embeddings")
    if s.fallback:
        raise ValueError("LLM_FALLBACK must be empty; OpenAI fallback is forbidden")

    prices_ok, prices_detail = readiness.check_prices(s)
    if not prices_ok:
        raise ValueError(f"Price check failed: {prices_detail}")
    db_ok, db_detail = readiness.check_database(s.database_url, s.embedding_dim)
    if not db_ok:
        raise ValueError(f"Database check failed: {db_detail}")
    provider_ok, provider_detail = await readiness.check_provider(s)
    if not provider_ok:
        raise ValueError(f"Chat model check failed: {provider_detail}")
    embedder_model = s.embedding_model or "gemini-embedding-001"
    embedding_ok, embedding_detail = await readiness.check_embedding_provider(
        s, model=embedder_model
    )
    if not embedding_ok:
        raise ValueError(f"Embedding model check failed: {embedding_detail}")

    from redis.asyncio import Redis

    client = Redis.from_url(s.redis_url, decode_responses=True, socket_timeout=15)
    prefix = "audit-copilot"
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    started_at = datetime.now(timezone.utc).isoformat()
    overall_started = time.monotonic()
    try:
        if not await client.ping():
            raise ValueError("Redis ping failed")
        limiter = RedisLimits(
            client, daily_spend_cap_usd=args.max_spend_usd, prefix=prefix
        )
        key = spend_key(prefix, day)
        spend_before = int(await client.get(key) or 0)
        result = await evaluate(
            "live", args.limit, spend_limiter=limiter, sample=args.sample
        )
        spend_after = int(await client.get(key) or 0)
        if spend_after > limiter.daily_cap_micro_usd:
            raise RuntimeError("Daily provider spend cap exceeded")
    finally:
        await client.aclose()

    case_rows = json.loads((ROOT / "evals/cases.json").read_text())
    gold_by_case = {row["id"]: row["category"] for row in case_rows}
    scenario_by_case = {row["id"]: row.get("scenario", "baseline") for row in case_rows}
    variants_summary = {}
    for name in ("single", "multi", "multi_no_retrieval"):
        row = result["variants"][name]
        non_error = sum(
            1
            for trace in result["traces"]
            if trace.get("variant") == name and "result" in trace
        )
        known_cost = row["known_generation_cost_usd"]
        variants_summary[name] = {
            **{
                key: row[key]
                for key in (
                    "accuracy",
                    "macro_precision",
                    "macro_recall",
                    "macro_f1",
                    "confidence_interval_95",
                    "errors",
                    "mean_seconds",
                    "p95_seconds",
                    "citation_existence_precision",
                    "claim_citation_existence_precision",
                    "unsupported_claims",
                    "labelled_citation_relevance_precision",
                    "generation_cost_usd",
                    "known_generation_cost_usd",
                    "unpriced_generation_calls",
                )
            },
            "non_error_findings": non_error,
            "known_cost_per_finding_usd": round(known_cost / non_error, 9)
            if non_error
            else None,
        }
    matrix = []
    for trace in result["traces"]:
        row = {
            "case": trace["case"],
            "gold": gold_by_case.get(trace["case"]),
            "scenario": scenario_by_case.get(trace["case"]),
            "variant": trace["variant"],
            "seconds": trace.get("seconds"),
            "known_generation_cost_usd": trace.get("known_generation_cost_usd"),
            "unpriced_generation_calls": trace.get("unpriced_generation_calls"),
        }
        if "result" in trace:
            finding = trace["result"]["finding"]
            row.update(
                {
                    "prediction": finding.get("category"),
                    "proposed_result": finding.get("result"),
                    "refused": finding.get("refused"),
                    "refusal_reason": finding.get("refusal_reason"),
                    "error_type": None,
                    "error_message": None,
                    "correct": finding.get("category") == gold_by_case.get(trace["case"]),
                }
            )
        else:
            row.update(
                {
                    "prediction": "error",
                    "proposed_result": None,
                    "refused": None,
                    "refusal_reason": None,
                    "error_type": trace.get("error_type"),
                    "error_message": trace.get("error_message"),
                    "correct": False,
                }
            )
        matrix.append(row)
    summary = {
        "status": "success",
        "claim_scope": result["claim_scope"],
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - overall_started, 3),
        "provider": s.provider,
        "chat_model": (
            s.gemini_model
            if s.provider == "gemini"
            else s.deepseek_model
            if s.provider == "deepseek"
            else s.openai_model
        ),
        "temperature": 0,
        "observed_models": result.get("models_used", []),
        "model_pin": (
            "single configured chat model used for all roles; no adjudicator override; "
            "DeepSeek thinking disabled; temperature 0"
            if s.provider == "deepseek"
            else "single configured chat model used for all roles; no adjudicator override"
        ),
        "embedding_provider": embedding_provider,
        "embedding_model": embedder_model,
        "agent_modes_evaluated": ["single", "multi", "multi_no_retrieval"],
        "limit": args.limit,
        "sample": args.sample,
        "case_ids": result["case_ids"],
        "case_categories": {
            row["id"]: row["category"] for row in case_rows if row["id"] in set(result["case_ids"])
        },
        "cases": result["cases"],
        "queries": result["queries"],
        "refusal_questions": result["refusal_questions"],
        "refusal_rate": result["refusal_rate"],
        "refusals": result["refusals"],
        "retrieval": {
            "top_k": result["retrieval"]["top_k"],
            "mean_recall_at_5": result["retrieval"]["mean_recall_at_5"],
            "queries_with_recall_ceiling_below_1": result["retrieval"][
                "queries_with_recall_ceiling_below_1"
            ],
            "all_relevant_items_retrieved_rate": result["retrieval"][
                "all_relevant_items_retrieved_rate"
            ],
        },
        "variants": variants_summary,
        "matrix": matrix,
        "usage_totals": result.get("usage_totals"),
        "known_generation_cost_usd": result.get("known_generation_cost_usd"),
        "unpriced_generation_calls": result.get("unpriced_generation_calls"),
        "spend": {
            "cap_usd": args.max_spend_usd,
            "redis_spend_before_usd": spend_before / 1_000_000,
            "redis_spend_after_usd": spend_after / 1_000_000,
            "redis_spend_delta_usd": (spend_after - spend_before) / 1_000_000,
            "accounting": (
                "Conservative Redis cap estimate using operator-supplied paid rates; "
                "failed or unpriced calls can consume a full reservation. Free-tier "
                "billing is operator-confirmed and is not queried by this script."
            ),
        },
        "limitations": result["limitations"],
        "database_check": db_detail,
        "price_check": prices_detail,
    }
    result["live_run"] = summary
    return result, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-live-calls", action="store_true")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=ROOT / ".env" if (ROOT / ".env").exists() else None,
    )
    parser.add_argument("--limit", type=int, default=5, help="number of cases, 1 to case count")
    parser.add_argument(
        "--sample",
        choices=["head", "stratified"],
        default="stratified",
        help="head takes the first N cases; stratified covers categories round-robin",
    )
    parser.add_argument("--max-spend-usd", type=float, default=1.0)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "artifacts" / "live-evaluation.json"
    )
    parser.add_argument(
        "--summary-output",
        type=Path,
        default=ROOT / "docs" / "results" / "live-evaluation-summary.json",
    )
    args = parser.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        result, summary = asyncio.run(run(args))
        exit_code = 0
    except Exception as exc:
        result = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "safe_error": str(exc)[:300],
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
        summary = result
        exit_code = 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, default=str) + "\n")
    args.summary_output.parent.mkdir(parents=True, exist_ok=True)
    args.summary_output.write_text(
        json.dumps(summary, indent=2, default=str) + "\n"
    )
    print(json.dumps(summary, indent=2, default=str))
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
