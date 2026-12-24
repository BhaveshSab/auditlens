import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from .agents import FixtureLLM, investigate, investigate_single
from .assetflow import AssetFlow, ScopeError, digest, project
from .config import Settings
from .demo import DemoAssetFlow
from .mcp_client import gateway
from .models import Investigate, Login, Review, ToolArgs
from .limits import DailySpendExceeded, LimitExceeded, LocalDemoLimits, RedisLimits, SpendPricingRequired
from .providers import LLM
from .retrieval import COMPANY_CORPUS, DemoRetrieval, PgRetrieval, make_embedder
from .store import StateConflict, Store
from .telemetry import summarize_usage


@dataclass
class Context:
    user: dict
    api: object
    token: str


def _same_review(stored, req):
    """Compare review bodies while staying compatible with pre-edit rows."""
    if not isinstance(stored, dict):
        return False
    current = req.model_dump()
    return (
        stored.get("action") == current["action"]
        and stored.get("note") == current["note"]
        and stored.get("finding_edit") == current.get("finding_edit")
    )


def create_app(
    settings=None,
    *,
    api_factory=None,
    login_factory=None,
    llm_factory=None,
    retrieval=None,
    gateway_factory=None,
    redis_client=None,
    limits=None,
):
    s = settings or Settings.env()
    store = Store(s.state_path)
    demo = DemoAssetFlow()
    app = FastAPI(title="AssetFlow AuditLens", version="0.1.0", docs_url="/docs")
    app.state.store = store
    app.state.demo = demo
    if limits is not None:
        shared_limits = limits
    elif s.redis_url:
        if redis_client is None:
            from redis.asyncio import Redis

            redis_client = Redis.from_url(s.redis_url, decode_responses=True)
        shared_limits = RedisLimits(redis_client, daily_spend_cap_usd=s.daily_spend_cap_usd)
    elif s.mode == "demo":
        shared_limits = LocalDemoLimits()
    else:
        raise ValueError("Redis-backed distributed limits are required outside demo mode")
    app.state.limits = shared_limits
    retrieval = retrieval or (
        DemoRetrieval(corpus_path=COMPANY_CORPUS)
        if s.mode == "demo"
        else PgRetrieval(
            s.database_url,
            make_embedder(
                s,
                spend_limiter=shared_limits
                if isinstance(shared_limits, RedisLimits)
                else None,
            ),
        )
    )

    async def close_limits_client():
        if isinstance(shared_limits, RedisLimits):
            await shared_limits.client.aclose()

    if isinstance(shared_limits, RedisLimits):
        app.router.add_event_handler("shutdown", close_limits_client)

    @app.middleware("http")
    async def safety(request, call_next):
        if request.method in {"POST", "PUT", "PATCH"}:
            body = await request.body()
            if len(body) > 16000:
                return JSONResponse({"detail": "Request too large"}, status_code=413)
        try:
            response = await call_next(request)
        except Exception:
            # Do not expose upstream bodies/URLs, prompts, tokens or SQL errors.
            return JSONResponse(
                {
                    "detail": "Operation failed; no successful application is implied. Retry review with the same proposal and note if its state is APPLYING."
                },
                status_code=502,
            )
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'"
        )
        return response

    async def auth(authorization: str = Header(default="")):
        if not authorization.startswith("Bearer ") or len(authorization) > 8192:
            raise HTTPException(401, "Bearer token required")
        token = authorization[7:]
        if s.mode == "demo":
            if token != "demo":
                raise HTTPException(401, "Demo token is demo")
            api = demo
        else:
            api = (
                api_factory(token) if api_factory else AssetFlow(s.assetflow_url, token)
            )
        try:
            user = await api.me()
            if user.get("role") not in {"ADMIN", "ASSET_MANAGER"}:
                raise HTTPException(403, "Manager access required")
            yield Context(user, api, token)
        except httpx.HTTPStatusError as e:
            raise HTTPException(
                e.response.status_code
                if e.response.status_code in {401, 403, 404, 409}
                else 502,
                "AssetFlow rejected the operation",
            ) from None
        except ScopeError:
            raise HTTPException(
                409, "Scope, cycle or evidence changed; reinvestigate"
            ) from None
        finally:
            await api.close()

    # Sign-in: exchange AssetFlow email/password for a JWT server-side so a
    # reviewer never has to paste a token. Credentials are forwarded once and
    # never logged or stored; only the returned JWT goes back to the browser
    # (kept in page memory, exactly like a pasted token).
    login_attempts: dict[str, list[float]] = {}
    LOGIN_WINDOW_SECONDS = 300.0
    LOGIN_MAX_ATTEMPTS = 8

    def _login_key(request: Request, email: str) -> str:
        forwarded = request.headers.get("x-forwarded-for", "")
        ip = forwarded.split(",")[0].strip() if forwarded else ""
        if not ip and request.client is not None:
            ip = request.client.host
        return sha256(f"{ip}|{email.strip().lower()}".encode()).hexdigest()

    @app.post("/api/session")
    async def create_session(req: Login, request: Request):
        if s.mode == "demo":
            raise HTTPException(
                400, "Sign-in is only available in live mode; use the demo token"
            )
        key = _login_key(request, req.email)
        now = time.monotonic()
        recent = [t for t in login_attempts.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        if len(recent) >= LOGIN_MAX_ATTEMPTS:
            raise HTTPException(
                429, "Too many sign-in attempts; try again in a few minutes"
            )
        recent.append(now)
        login_attempts[key] = recent
        try:
            if login_factory is not None:
                data = await login_factory(req.email.strip(), req.password)
            else:
                client = AssetFlow(s.assetflow_url, "")
                try:
                    data = await client.login(req.email.strip(), req.password)
                finally:
                    await client.close()
        except httpx.HTTPStatusError as e:
            if e.response.status_code in {400, 401, 403}:
                raise HTTPException(401, "Invalid email or password") from None
            raise HTTPException(502, "AssetFlow rejected the operation") from None
        except ScopeError:
            raise HTTPException(502, "AssetFlow rejected the operation") from None
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise HTTPException(502, "AssetFlow rejected the operation")
        api = api_factory(token) if api_factory else AssetFlow(s.assetflow_url, token)
        try:
            me = await api.me()
        except httpx.HTTPStatusError:
            raise HTTPException(502, "AssetFlow rejected the operation") from None
        finally:
            await api.close()
        if me.get("role") not in {"ADMIN", "ASSET_MANAGER"}:
            raise HTTPException(403, "Manager access required")
        login_attempts.pop(key, None)
        return {
            "token": token,
            "user": {k: me.get(k) for k in ("id", "name", "email", "role")},
        }

    @app.exception_handler(KeyError)
    async def missing(_, exc):
        return JSONResponse({"detail": "Finding not found"}, status_code=404)

    @app.exception_handler(StateConflict)
    async def conflict(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    llm_check = {"at": None, "result": {"verified": False, "provider": None, "model": None}}
    llm_check_lock = asyncio.Lock()

    @app.get("/health")
    async def health():
        verification = llm_check["result"]
        if s.mode == "live":
            async with llm_check_lock:
                if llm_check["at"] is None or time.monotonic() - llm_check["at"] >= 60:
                    llm_instance = (
                        llm_factory()
                        if llm_factory
                        else LLM(
                            s,
                            spend_limiter=shared_limits
                            if isinstance(shared_limits, RedisLimits)
                            else None,
                        )
                    )
                    try:
                        llm_check["result"] = await llm_instance.verify()
                    except Exception:
                        llm_check["result"] = {
                            "verified": False,
                            "provider": None,
                            "model": None,
                        }
                    llm_check["at"] = time.monotonic()
                verification = llm_check["result"]
        return {
            "status": "ok",
            "mode": s.mode,
            "agent_mode": s.agent_mode,
            "live_llm_verified": bool(verification.get("verified")),
            "live_llm_provider": verification.get("provider"),
            "live_llm_model": verification.get("model"),
        }

    @app.get("/api/findings")
    async def list_findings(c: Context = Depends(auth)):
        return store.list(c.user["id"])

    @app.post("/api/investigations", status_code=201)
    async def start(req: Investigate, c: Context = Depends(auth)):
        try:
            lease = await shared_limits.acquire(c.user["id"])
        except LimitExceeded as exc:
            raise HTTPException(429, str(exc)) from None
        try:
            llm = (
                llm_factory()
                if llm_factory
                else (
                    FixtureLLM()
                    if s.mode == "demo"
                    else LLM(s, spend_limiter=shared_limits)
                )
            )

            @asynccontextmanager
            async def local_gateway():
                yield c.api

            factory = gateway_factory or (
                lambda token, settings: (
                    local_gateway() if s.mode == "demo" else gateway(token, settings)
                )
            )
            embedding_usage = getattr(
                getattr(retrieval, "embedder", None), "usage", None
            )
            embedding_start = (
                len(embedding_usage) if isinstance(embedding_usage, list) else 0
            )
            started = time.monotonic()
            async with asyncio.timeout(s.max_seconds):
                async with factory(c.token, s) as tools:
                    runner = investigate_single if s.agent_mode == "single" else investigate
                    data = await runner(
                        req, tools, retrieval, llm, s.max_seconds, s.relevance_threshold
                    )
            item_evidence = next(
                e["data"] for e in data["evidence"] if e["tool"] == "get_audit_item"
            )
            elapsed = time.monotonic() - started
            usage = getattr(getattr(llm, "budget", None), "usage", [])
            new_embedding_usage = (
                embedding_usage[embedding_start:]
                if isinstance(embedding_usage, list)
                else []
            )
            data.update(
                {
                    "request": req.model_dump(),
                    "item_updated_at": item_evidence["updatedAt"],
                    "mode": s.mode,
                    "elapsed_seconds": elapsed,
                    "usage": usage,
                    "embedding_usage": new_embedding_usage,
                    "telemetry": summarize_usage(
                        usage, new_embedding_usage, elapsed
                    ),
                    "verification": "fixture-only"
                    if s.mode == "demo"
                    else "live-provider-output-not-independently-adjudicated",
                }
            )
            return store.create(c.user["id"], data)
        except DailySpendExceeded as exc:
            raise HTTPException(429, str(exc)) from None
        except SpendPricingRequired as exc:
            raise HTTPException(503, str(exc)) from None
        finally:
            await shared_limits.release(c.user["id"], lease)

    @app.get("/api/findings/{fid}")
    async def get_finding(fid: str, c: Context = Depends(auth)):
        return store.get(fid, c.user["id"])

    @app.delete("/api/findings/{fid}")
    async def delete_finding(fid: str, c: Context = Depends(auth)):
        return store.delete(fid, c.user["id"])

    if s.mode == "demo":

        @app.post("/api/demo/change-asset")
        async def demo_change_asset(c: Context = Depends(auth)):
            """Synthetic-only helper for the stale-evidence review drill."""
            version = demo.simulate_change()
            return {"changed": True, "updatedAt": version, "demo": True}

    @app.post("/api/findings/{fid}/review")
    async def review(fid: str, req: Review, c: Context = Depends(auth)):
        row = store.get(fid, c.user["id"])
        payload = row["payload"]
        f = payload["finding"]
        if row["state"] == "APPLIED":
            if not _same_review(row["review"], req):
                raise StateConflict("Decision already applied with a different review")
            return row
        if row["state"] == "APPLYING" and not _same_review(row["review"], req):
            raise StateConflict("Retry must use the original approval and note")
        if time.time() - row["created"] > 86400 and row["state"] != "APPLYING":
            raise StateConflict("Proposal expired; reinvestigate")
        if req.action == "reject":
            store.transition(
                fid, c.user["id"], {"AWAITING_REVIEW"}, "REJECTED", req.model_dump()
            )
            return store.get(fid, c.user["id"])
        if f["refused"] or f["result"] is None:
            raise StateConflict("Refused findings cannot be applied")
        edit = req.finding_edit
        approved = (
            {
                **f,
                "cause": edit.cause,
                "recommended_action": edit.recommended_action,
            }
            if edit is not None
            else f
        )
        args = ToolArgs(
            cycle_id=payload["request"]["cycle_id"],
            item_id=payload["request"]["item_id"],
        )
        if row["state"] != "APPLYING":
            if row["state"] != "AWAITING_REVIEW":
                raise StateConflict("Finding is not awaiting review")
            # Reject stale fetched context before the first write attempt.
            for old in payload["evidence"]:
                current = project(await c.api.tool(old["tool"], args), old["tool"])
                if digest(current) != old["record_hash"]:
                    raise StateConflict("Evidence changed since investigation; reinvestigate")
            store.transition(
                fid, c.user["id"], {"AWAITING_REVIEW"}, "APPLYING", req.model_dump()
            )
        # Persist APPLYING before I/O. An ambiguous response is retryable using
        # the identical server-side idempotency key/body, never a new key.
        receipt = await c.api.apply(
            args,
            fid,
            payload["item_updated_at"],
            approved["result"],
            req.note,
            approved["evidence_ids"],
            [r["clause_id"] for r in approved["policy_refs"]],
        )
        store.transition(
            fid,
            c.user["id"],
            {"APPLYING", "APPLIED"},
            "APPLIED",
            req.model_dump(),
            receipt,
        )
        return store.get(fid, c.user["id"])

    ui = Path(__file__).resolve().parents[1] / "ui" / "dist"
    if ui.exists():
        from fastapi.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=ui, html=True), name="review-ui")
    return app
