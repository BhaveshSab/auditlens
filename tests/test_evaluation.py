import pytest

from audit_copilot.evaluate import classification, evaluate, percentile, select_cases


def test_stratified_small_batch_covers_each_category_once():
    import json
    from pathlib import Path

    cases = json.loads((Path(__file__).resolve().parents[1] / "evals/cases.json").read_text())
    picked = select_cases(cases, 8, "stratified")
    assert [c["category"] for c in picked] == [
        "clean",
        "transferred",
        "maintenance",
        "disposed",
        "missing",
        "damaged",
        "duplicate_tag",
        "insufficient_evidence",
    ]
    assert [c["id"] for c in select_cases(cases, 5, "stratified")] == [
        "case-01",
        "case-11",
        "case-15",
        "case-19",
        "case-22",
    ]
    assert [c["id"] for c in select_cases(cases, 5, "head")] == [
        "case-01",
        "case-02",
        "case-03",
        "case-04",
        "case-05",
    ]


def test_metrics_not_manufactured():
    result = classification(
        ["clean", "missing", "missing"], ["missing", "missing", "insufficient_evidence"]
    )
    assert result["false_findings_on_clean"] == 1
    assert result["per_class"]["missing"]["precision"] == 0.5
    assert result["per_class"]["missing"]["recall"] == 0.5
    assert percentile([1, 2, 3], 0.95) == 3


async def test_full_fixture_eval_is_labelled_and_retains_errors():
    result = await evaluate()
    assert (
        result["cases"] == 62
        and result["queries"] == 40
        and result["refusal_questions"] == 10
    )
    assert result["mode"] == "fixture"
    assert "NOT MODEL QUALITY" in result["claim_scope"]
    assert set(result["variants"]) == {"single", "multi", "multi_no_retrieval"}
    assert len(result["traces"]) == 186
    assert result["case_scenarios"]["conflicting_evidence"] == 5
    assert result["case_scenarios"]["stale_policy_version"] == 5
    assert result["case_scenarios"]["missing_records"] == 5
    assert result["case_scenarios"]["prompt_injection_in_record"] == 15
    assert result["case_scenarios"]["prompt_injection_in_policy"] == 2
    assert result["claim_support_evaluation"]["pairs"] == 30
    assert result["claim_support_evaluation"]["label_provenance"] == "synthetic, single labeller"
    assert result["claim_support_evaluation"]["citation_existence_precision"] == 28 / 30
    retrieval = result["retrieval"]
    assert retrieval["fixture_only"] is True
    assert "NOT MODEL QUALITY" in retrieval["claim_scope"]
    assert retrieval["misses"]
    assert retrieval["top_k"] == 5
    assert retrieval["relevant_items_per_query_mean"] == 6.0
    assert retrieval["top_k_ceiling_mean_recall_at_5"] == pytest.approx(5 / 6)
    assert retrieval["queries_with_recall_ceiling_below_1"] == 40
    assert retrieval["all_relevant_items_retrieved_rate"] == 0.0
    assert retrieval["all_relevant_items_retrieved_count"] == 0
    assert retrieval["avoidable_wrong_topic_top5_total"] == 5
    assert retrieval["avoidable_wrong_topic_top5_queries"] == 5
    assert retrieval["mean_recall_at_5"] == pytest.approx(0.8125)
    assert len(retrieval["misses"]) == 40
    assert all(q["relevant_count"] == 6 for q in retrieval["per_query"])
    assert all(
        q["recall_at_5_ceiling"] == pytest.approx(5 / 6)
        for q in retrieval["per_query"]
    )
    assert result["refusal_rate"] == 1.0
    for v in result["variants"].values():
        assert v["fixture_only"] is True
        assert "NOT MODEL QUALITY" in v["claim_scope"]
        assert v["total_cost_usd"] is None
        assert 0 <= v["accuracy"] <= 1
        assert "confusion_matrix" in v
        assert set(v["confidence_interval_95"]) >= {"macro_precision", "macro_recall", "macro_f1"}
        assert "claim_citation_existence_precision" in v
