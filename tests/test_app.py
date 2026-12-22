import json

import httpx
import pytest
from audit_copilot.app import create_app
from audit_copilot.config import Settings


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(state_path=str(tmp_path / "state.db")))


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer demo"},
    ) as c:
        yield c


async def propose(c):
    r = await c.post(
        "/api/investigations",
        json={
            "cycle_id": "demo-cycle",
            "item_id": "demo-item",
            "question": "missing asset transfer custody human approval",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_complete_demo_human_approval_and_retry(client, app):
    row = await propose(client)
    assert row["payload"]["verification"] == "fixture-only"
    assert row["state"] == "AWAITING_REVIEW"
    assert all(len(e["record_hash"]) == 64 for e in row["payload"]["evidence"])
    assert app.state.demo.mark == "MISSING"
    body = {"action": "approve", "note": "Demo human reviewed source facts"}
    r = await client.post(f"/api/findings/{row['id']}/review", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "APPLIED"
    retry = await client.post(f"/api/findings/{row['id']}/review", json=body)
    assert retry.json()["receipt"] == r.json()["receipt"]
    with app.state.store.connect() as db:
        assert (
            db.execute("SELECT count(*) FROM event WHERE state='APPLIED'").fetchone()[0]
            == 1
        )
    assert "Bearer" not in json.dumps(app.state.store.get(row["id"], "demo-reviewer"))


async def test_reject_never_applies(client, app):
    row = await propose(client)
    r = await client.post(
        f"/api/findings/{row['id']}/review",
        json={"action": "reject", "note": "Need better evidence"},
    )
    assert r.status_code == 200 and r.json()["state"] == "REJECTED"
    assert not app.state.demo.applied
    assert (
        await client.post(
            f"/api/findings/{row['id']}/review",
            json={"action": "approve", "note": "Changed mind"},
        )
    ).status_code == 409


async def test_stale_proposal(client, app):
    row = await propose(client)
    app.state.demo.version = "2026-02-01T00:00:00.000Z"
    stale = await client.post(
        f"/api/findings/{row['id']}/review",
        json={"action": "approve", "note": "Approve"},
    )
    assert stale.status_code == 409
    assert "changed since investigation" in stale.json()["detail"].lower()
    assert not app.state.demo.applied


async def test_ambiguous_write_retry_reuses_key(client, app, monkeypatch):
    row = await propose(client)
    original = app.state.demo.apply
    called = 0

    async def flaky(*a, **kw):
        nonlocal called
        result = await original(*a, **kw)
        called += 1
        if called == 1:
            raise httpx.ReadTimeout("response lost")
        return result

    monkeypatch.setattr(app.state.demo, "apply", flaky)
    body = {"action": "approve", "note": "Stable approval"}
    assert (
        await client.post(f"/api/findings/{row['id']}/review", json=body)
    ).status_code == 502
    assert app.state.store.get(row["id"], "demo-reviewer")["state"] == "APPLYING"
    wrong = await client.post(
        f"/api/findings/{row['id']}/review", json={**body, "note": "Changed"}
    )
    assert wrong.status_code == 409
    retry = await client.post(f"/api/findings/{row['id']}/review", json=body)
    assert retry.status_code == 200 and retry.json()["state"] == "APPLIED"
    assert len(app.state.demo.applied) == 1


async def test_auth_validation_and_scope(client):
    assert (
        await client.get("/api/findings", headers={"Authorization": ""})
    ).status_code == 401
    assert (
        await client.get("/api/findings", headers={"Authorization": "Bearer wrong"})
    ).status_code == 401
    assert (
        await client.post(
            "/api/investigations", json={"cycle_id": "../secret", "item_id": "x"}
        )
    ).status_code == 422
    assert (
        await client.post(
            "/api/investigations",
            json={"cycle_id": "demo-cycle", "item_id": "demo-item", "role": "ADMIN"},
        )
    ).status_code == 422
    assert (
        await client.post(
            "/api/investigations", json={"cycle_id": "other", "item_id": "demo-item"}
        )
    ).status_code == 409
    assert (await client.get("/api/findings/not-found")).status_code == 404
    r = await client.post("/api/investigations", content="x" * 16001)
    assert r.status_code == 413


async def test_owner_isolation_and_expiry(client, app):
    row = await propose(client)
    with app.state.store.connect() as db:
        db.execute("UPDATE finding SET owner='different' WHERE id=?", (row["id"],))
    assert (await client.get(f"/api/findings/{row['id']}")).status_code == 404
    with app.state.store.connect() as db:
        db.execute(
            "UPDATE finding SET owner='demo-reviewer',created=0 WHERE id=?",
            (row["id"],),
        )
    assert (
        await client.post(
            f"/api/findings/{row['id']}/review",
            json={"action": "approve", "note": "Approve"},
        )
    ).status_code == 409


async def test_headers_list_and_health(client):
    row = await propose(client)
    r = await client.get("/api/findings")
    assert r.json()[0]["id"] == row["id"]
    assert r.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    health = (await client.get("/health")).json()
    assert health["mode"] == "demo" and health["agent_mode"] == "single"
    assert health["live_llm_verified"] is False


async def test_delete_finding_cleanup_path(client, app):
    row = await propose(client)
    r = await client.delete(f"/api/findings/{row['id']}")
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": True, "id": row["id"]}
    assert (await client.get(f"/api/findings/{row['id']}")).status_code == 404
    with app.state.store.connect() as db:
        count = db.execute(
            "SELECT count(*) FROM event WHERE finding_id=?", (row["id"],)
        ).fetchone()[0]
        assert count == 0

    second = await propose(client)
    app.state.store.transition(
        second["id"],
        "demo-reviewer",
        {"AWAITING_REVIEW"},
        "APPLYING",
        {"action": "approve", "note": "In flight"},
    )
    blocked = await client.delete(f"/api/findings/{second['id']}")
    assert blocked.status_code == 409


async def test_reviewer_edit_is_stored_with_model_draft_and_is_idempotent(client):
    row = await propose(client)
    draft = row["payload"]["finding"]
    edit = {
        "cause": "Reviewer confirmed the transfer dates and receiving custodian.",
        "recommended_action": "Contact the custodian and record the physical count.",
    }
    body = {
        "action": "approve",
        "note": "Approved after checking the source records",
        "finding_edit": edit,
    }
    r = await client.post(f"/api/findings/{row['id']}/review", json=body)
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["state"] == "APPLIED"
    assert applied["review"]["finding_edit"] == edit
    # The model draft is retained unchanged next to the reviewer edit.
    assert applied["payload"]["finding"]["cause"] == draft["cause"]
    assert (
        applied["payload"]["finding"]["recommended_action"]
        == draft["recommended_action"]
    )
    retry = await client.post(f"/api/findings/{row['id']}/review", json=body)
    assert retry.status_code == 200
    assert retry.json()["receipt"] == applied["receipt"]
    changed = await client.post(
        f"/api/findings/{row['id']}/review",
        json={**body, "finding_edit": {**edit, "cause": "Different edit"}},
    )
    assert changed.status_code == 409


async def test_reviewer_edit_validation_and_reject_rules(client):
    row = await propose(client)
    for edit, code in [
        ({"cause": "   ", "recommended_action": "Ask a human"}, 422),
        (
            {"cause": "Contact alice@example.test", "recommended_action": "Ask a human"},
            422,
        ),
    ]:
        r = await client.post(
            f"/api/findings/{row['id']}/review",
            json={"action": "approve", "note": "Checked", "finding_edit": edit},
        )
        assert r.status_code == code
    reject = await client.post(
        f"/api/findings/{row['id']}/review",
        json={
            "action": "reject",
            "note": "Not enough evidence",
            "finding_edit": {"cause": "Edited", "recommended_action": "Retry"},
        },
    )
    assert reject.status_code == 422


async def test_demo_stale_change_drill_blocks_then_reinvestigates(client, app):
    row = await propose(client)
    changed = await client.post("/api/demo/change-asset")
    assert changed.status_code == 200, changed.text
    assert changed.json()["changed"] is True
    blocked = await client.post(
        f"/api/findings/{row['id']}/review",
        json={"action": "approve", "note": "Approve after change"},
    )
    assert blocked.status_code == 409
    assert "changed since investigation" in blocked.json()["detail"].lower()
    assert not app.state.demo.applied
    fresh = await propose(client)
    assert fresh["id"] != row["id"]
    assert fresh["payload"]["item_updated_at"] != row["payload"]["item_updated_at"]
    assert fresh["payload"]["evidence"][0]["record_hash"] != row["payload"]["evidence"][0]["record_hash"]
    approved = await client.post(
        f"/api/findings/{fresh['id']}/review",
        json={"action": "approve", "note": "Reviewed current records"},
    )
    assert approved.status_code == 200
    assert approved.json()["state"] == "APPLIED"


async def test_telemetry_company_corpus_and_refusal_reason_in_payload(client):
    row = await propose(client)
    payload = row["payload"]
    telemetry = payload["telemetry"]
    assert telemetry["generation_calls"] == 0
    assert telemetry["embedding_calls"] == 0
    assert telemetry["input_tokens"] == 0
    assert telemetry["total_cost_usd"] == 0.0
    assert telemetry["cost_complete"] is True
    assert telemetry["elapsed_seconds"] >= 0
    assert payload["clauses"]
    assert all(c["id"].startswith("AF-POL-") for c in payload["clauses"])
    assert any("authored-company-demo-policy" in c["source"] for c in payload["clauses"])

    refused = await client.post(
        "/api/investigations",
        json={
            "cycle_id": "demo-cycle",
            "item_id": "demo-item",
            "question": "zyxwvutsrqponmlkjihg",
        },
    )
    assert refused.status_code == 201, refused.text
    body = refused.json()
    assert body["state"] == "REFUSED"
    assert body["payload"]["finding"]["refused"] is True
    assert body["payload"]["finding"]["refusal_reason"] == "low_relevance"
    assert body["payload"]["telemetry"]["generation_calls"] == 0


async def test_health_checks_live_provider_and_caches(tmp_path, monkeypatch):
    from audit_copilot.limits import LocalDemoLimits
    from audit_copilot.providers import LLM
    from audit_copilot.retrieval import DemoRetrieval

    monkeypatch.setenv("GEMINI_API_KEY", "test-not-real")
    # Fresh Linux CI runners can have uptime below 60 seconds; the cold-cache
    # sentinel must not depend on a large monotonic clock value.
    monkeypatch.setattr("audit_copilot.app.time.monotonic", lambda: 5.0)
    calls = []

    def handle(req):
        calls.append(str(req.url))
        assert req.method == "GET"
        assert req.headers["x-goog-api-key"] == "test-not-real"
        return httpx.Response(200, json={"name": "models/test"})

    settings = Settings(
        mode="live", provider="gemini", state_path=str(tmp_path / "live.db")
    )
    live_app = create_app(
        settings,
        limits=LocalDemoLimits(),
        retrieval=DemoRetrieval(),
        llm_factory=lambda: LLM(settings, transport=httpx.MockTransport(handle)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=live_app), base_url="http://test"
    ) as c:
        first = (await c.get("/health")).json()
        second = (await c.get("/health")).json()
    assert first["live_llm_verified"] is True
    assert first["live_llm_provider"] == "gemini"
    assert first["live_llm_model"] == "gemini-3.5-flash-lite"
    assert second["live_llm_verified"] is True
    assert len(calls) == 1
