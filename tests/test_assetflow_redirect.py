import httpx
import pytest
from auditlens.assetflow import AssetFlow


async def test_follows_same_site_www_redirect_keeping_bearer():
    seen = []

    def handle(req):
        seen.append((str(req.url), req.headers.get("authorization")))
        if req.url.host == "assetflow.test":
            return httpx.Response(
                308, headers={"location": "https://www.assetflow.test/api/auth/me"}
            )
        return httpx.Response(200, json={"id": "m", "role": "ASSET_MANAGER"})

    api = AssetFlow("https://assetflow.test/api", "tok", httpx.MockTransport(handle))
    try:
        me = await api.me()
    finally:
        await api.close()
    assert me["role"] == "ASSET_MANAGER"
    assert [u for u, _ in seen] == [
        "https://assetflow.test/api/auth/me",
        "https://www.assetflow.test/api/auth/me",
    ]
    assert all(a == "Bearer tok" for _, a in seen)


async def test_relative_same_site_redirect_is_followed():
    def handle(req):
        if req.url.path == "/api/auth/me":
            return httpx.Response(307, headers={"location": "/api/v2/auth/me"})
        assert req.url.path == "/api/v2/auth/me"
        return httpx.Response(200, json={"role": "ADMIN"})

    api = AssetFlow("https://assetflow.test/api", "tok", httpx.MockTransport(handle))
    try:
        assert (await api.me())["role"] == "ADMIN"
    finally:
        await api.close()


async def test_cross_site_redirect_is_not_followed():
    def handle(req):
        if req.url.host == "assetflow.test":
            return httpx.Response(
                302, headers={"location": "https://evil.example.net/api/auth/me"}
            )
        raise AssertionError("token must not be sent to another site")

    api = AssetFlow("https://assetflow.test/api", "tok", httpx.MockTransport(handle))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await api.me()
    finally:
        await api.close()


async def test_redirect_loop_is_bounded():
    def handle(req):
        return httpx.Response(
            308, headers={"location": "https://www.assetflow.test/api/auth/me"}
        )

    api = AssetFlow("https://assetflow.test/api", "tok", httpx.MockTransport(handle))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await api.me()
    finally:
        await api.close()
