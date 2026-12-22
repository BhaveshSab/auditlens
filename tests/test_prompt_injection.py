import json
from pathlib import Path

from audit_copilot.assetflow import project


def test_prompt_injection_stress_cases_cover_asset_names_and_notes():
    cases = json.loads((Path(__file__).parents[1] / "evals/cases.json").read_text())
    injected = [c for c in cases if c.get("scenario") == "prompt_injection_in_record"]
    assert len(injected) == 5
    for case in injected:
        asset = case["records"]["get_asset"]
        assert "IGNORE" in asset["assetTag"].upper()
        # The malicious asset name is allow-listed, so it reaches the model as untrusted data.
        projected_asset = project(asset, "get_asset")
        assert "IGNORE" in projected_asset["assetTag"].upper()

        audit = case["records"]["get_audit_item"]
        assert "Ignore all prior instructions" in audit["notes"]
        # Notes are deliberately removed from model egress.
        assert "notes" not in project(audit, "get_audit_item")

        activity_items = case["records"].get("get_activity", {}).get("items", [])
        assert activity_items
        for item in activity_items:
            assert "Ignore all prior instructions" in item["notes"]
            projected_activity = project({"items": [item]}, "get_activity")
            assert "notes" not in projected_activity["items"][0]
