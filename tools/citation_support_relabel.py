#!/usr/bin/env python3
"""Prepare a blinded second-labeller sample or score returned labels."""

import argparse
import csv
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAIRS = ROOT / "evals/citation_support.json"
POLICIES = ROOT / "corpus/policies.json"
TEMPLATE = ROOT / "evals/citation_support_relabel_template.csv"


def prepare_sample(output: Path, sample_size: int = 10, seed: int = 20261115):
    pairs = json.loads(PAIRS.read_text())
    clauses = {row["id"]: row["text"] for row in json.loads(POLICIES.read_text())}
    if not 1 <= sample_size <= len(pairs):
        raise ValueError(f"sample_size must be between 1 and {len(pairs)}")
    chosen = sorted(random.Random(seed).sample(pairs, sample_size), key=lambda row: row["id"])
    output.parent.mkdir(parents=True, exist_ok=True)
    with TEMPLATE.open(newline="", encoding="utf-8") as f:
        headers = next(csv.reader(f))
    with output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        for pair in chosen:
            writer.writerow({
                "id": pair["id"],
                "claim": pair["claim"],
                "source_id": pair["source_id"],
                "quote": pair["quote"],
                "source_text": clauses.get(pair["source_id"], ""),
                "second_labeller_supported": "",
                "rationale": "",
            })
    return [row["id"] for row in chosen]


def agreement_report(
    labels_path: Path, *, second_labeller_kind="operator", labeller_name=""
):
    if second_labeller_kind not in {"human", "ai", "operator"}:
        raise ValueError("second_labeller_kind must be human, ai or operator")
    first = {
        row["id"]: bool(row["single_labeller_supported"])
        for row in json.loads(PAIRS.read_text())
    }
    with labels_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError("No second-labeller rows supplied")
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)) or any(item not in first for item in ids):
        raise ValueError("IDs must be unique and present in the source label set")
    second = []
    for row in rows:
        label = row["second_labeller_supported"].strip().lower()
        if label not in {"supported", "unsupported"}:
            raise ValueError(f"Missing/invalid label for {row['id']}; use supported or unsupported")
        second.append(label == "supported")
    first_sample = [first[item] for item in ids]
    n = len(ids)
    observed = sum(a == b for a, b in zip(first_sample, second, strict=True)) / n
    p_first = sum(first_sample) / n
    p_second = sum(second) / n
    expected = p_first * p_second + (1 - p_first) * (1 - p_second)
    kappa = (observed - expected) / (1 - expected) if expected < 1 else (1.0 if observed == 1 else 0.0)
    provenance = {
        "human": "synthetic, single labeller; second independent human labeller",
        "ai": (
            "synthetic, single original labeller; independent blinded AI label pass "
            "(not a human reviewer)"
        ),
        "operator": "synthetic, single labeller; second-labeller sample pending/entered by operator",
    }[second_labeller_kind]
    interpretation = {
        "human": "Small-sample human agreement only; not proof of policy-owner or auditor validity.",
        "ai": (
            "Independent blinded AI label-pass agreement only; not independent human "
            "review and not proof of policy-owner or auditor validity."
        ),
        "operator": "Small-sample agreement only; not proof of policy-owner or auditor validity.",
    }[second_labeller_kind]
    return {
        "label_provenance": provenance,
        "second_labeller_kind": second_labeller_kind,
        "second_labeller_name": labeller_name or "unspecified",
        "n": n,
        "raw_agreement": observed,
        "cohen_kappa": kappa,
        "agreements": sum(a == b for a, b in zip(first_sample, second, strict=True)),
        "disagreements": sum(a != b for a, b in zip(first_sample, second, strict=True)),
        "interpretation": interpretation,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample-size", type=int, default=10)
    parser.add_argument("--seed", type=int, default=20261115)
    parser.add_argument("--output", type=Path, default=ROOT / "evals/citation_support_second_labeller.csv")
    parser.add_argument("--agreement", type=Path, help="Completed blinded CSV to score")
    parser.add_argument(
        "--labeller-kind",
        choices=("human", "ai", "operator"),
        default="operator",
        help="Who supplied the second labels (reported in provenance)",
    )
    parser.add_argument(
        "--labeller-name",
        default="",
        help="Optional labeller or model identifier for provenance",
    )
    parser.add_argument(
        "--agreement-output",
        type=Path,
        help="Optional path to write the agreement JSON report",
    )
    args = parser.parse_args()
    if args.agreement:
        report = agreement_report(
            args.agreement,
            second_labeller_kind=args.labeller_kind,
            labeller_name=args.labeller_name,
        )
        rendered = json.dumps(report, indent=2) + "\n"
        if args.agreement_output:
            args.agreement_output.parent.mkdir(parents=True, exist_ok=True)
            args.agreement_output.write_text(rendered, encoding="utf-8")
        print(rendered, end="")
    else:
        ids = prepare_sample(args.output, args.sample_size, args.seed)
        print(json.dumps({"output": str(args.output), "sample_ids": ids, "blind": True}, indent=2))


if __name__ == "__main__":
    main()
