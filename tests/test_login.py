import httpx
import pytest
from auditlens.app import create_app
from auditlens.config import Settings
from auditlens.limits import LocalDemoLimits
from auditlens.retrieval import DemoRetrieval


class FakeApi:
    def __init__(self, role="ASSET_MANAGER"):
        self.role = role

    async def me(self):
        return {
            "id": "manager-1",
            "name": "Manav Manager",
            "email": "manager@assetflow.com",
            "role": self.role,
        }

    async def close(self):
        pass


def make_app(tmp_path, *, login, role="ASSET_MANAGER", mode="live"):
    settings = Settings(
        mode=mode,
        provider="gemini",
        state_path=str(tmp_path / "state.db"),
    )
    return create_app(
        settings,
        limits=LocalDemoLimits(),
        retrieval=DemoRetrieval(),
        login_factory=login,
        api_factory=lambda token: FakeApi(role),
    )


def status_error(code):
    return httpx.HTTPStatusError(
        "upstream",
        request=httpx.Request("POST", "https://assetflow.test/api/auth/login"),
        response=httpx.Response(code),
    )


async def test_sign_in_returns_token_and_user(tmp_path):
    seen = []

    async def login(email, password):
        seen.append((email, password))
        return {"token": "jwt-from-assetflow", "user": {"id": "manager-1"}}

    app = make_app(tmp_path, login=login)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/api/session",
            json={"email": "  manager@assetflow.com ", "password": "password123"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["token"] == "jwt-from-assetflow"
        assert body["user"] == {
            "id": "manager-1",
            "name": "Manav Manager",
            "email": "manager@assetflow.com",
            "role": "ASSET_MANAGER",
        }
        assert seen == [("manager@assetflow.com", "password123")]
        # The returned token works on the normal routes.
        assert (await c.get("/api/findings", headers={"Authorization": "Bearer jwt-from-assetflow"})).status_code == 200


async def test_bad_credentials_are_generic_401(tmp_path):
    async def login(email, password):
        raise status_error(401)

    app = make_app(tmp_path, login=login)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/api/session",
            json={"email": "manager@assetflow.com", "password": "wrong-password"},
        )
    assert r.status_code == 401
    assert r.json()["detail"] == "Invalid email or password"


async def test_non_manager_is_rejected(tmp_path):
    async def login(email, password):
        return {"token": "employee-jwt"}

    app = make_app(tmp_path, login=login, role="EMPLOYEE")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/api/session",
            json={"email": "demo.employee@assetflow.com", "password": "password123"},
        )
    assert r.status_code == 403
    assert r.json()["detail"] == "Manager access required"


async def test_demo_mode_has_no_sign_in(tmp_path):
    async def login(email, password):
        raise AssertionError("must not be called in demo mode")

    app = make_app(tmp_path, login=login, mode="demo")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/api/session",
            json={"email": "manager@assetflow.com", "password": "password123"},
        )
    assert r.status_code == 400


async def test_attempts_are_throttled(tmp_path):
    async def login(email, password):
        raise status_error(401)

    app = make_app(tmp_path, login=login)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        codes = []
        for _ in range(9):
            r = await c.post(
                "/api/session",
                json={"email": "manager@assetflow.com", "password": "nope"},
            )
            codes.append(r.status_code)
    assert codes[:8] == [401] * 8
    assert codes[8] == 429


async def test_login_body_is_validated(tmp_path):
    async def login(email, password):
        raise AssertionError("must not be called")

    app = make_app(tmp_path, login=login)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        assert (await c.post("/api/session", json={"email": "not-an-email", "password": "x"})).status_code == 422
        assert (await c.post("/api/session", json={"email": "manager@assetflow.com"})).status_code == 422
        assert (
            await c.post(
                "/api/session",
                json={"email": "manager@assetflow.com", "password": "x", "role": "ADMIN"},
            )
        ).status_code == 422
