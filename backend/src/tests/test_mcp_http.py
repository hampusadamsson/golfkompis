"""Integration tests for the /mcp/ endpoint mounted on the FastAPI app."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

import pytest
from asgi_lifespan import LifespanManager

from golfkompis import mcp_server


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture(scope="module")
async def mcp_app(tmp_path_factory: pytest.TempPathFactory) -> AsyncGenerator[Any]:  # pyright: ignore[reportUnknownParameterType]
    """The real FastAPI app with MCP_ENABLED=1 and an isolated users DB."""
    tmp = tmp_path_factory.mktemp("mcp_db")
    tmp_url = f"sqlite+aiosqlite:///{tmp / 'users.db'}"

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import golfkompis.users.db as users_db

    test_engine = create_async_engine(tmp_url)
    users_db._engine = test_engine  # pyright: ignore[reportPrivateUsage]
    users_db._async_session_maker = async_sessionmaker(  # pyright: ignore[reportPrivateUsage]
        test_engine, expire_on_commit=False
    )

    import golfkompis.app as app_module

    with patch.object(app_module.settings, "mcp_enabled", True):
        # Re-run the module-level mount with MCP enabled.
        endpoint = mcp_server.McpEndpoint(path="/")
        app_module.app.router.routes.insert(0, _mount_route(app_module.app, endpoint))
        app_module._mcp_endpoint = endpoint  # pyright: ignore[reportPrivateUsage]

    async with LifespanManager(app_module.app):
        yield app_module.app


def _mount_route(app: Any, endpoint: mcp_server.McpEndpoint) -> Any:
    from starlette.routing import Mount

    return Mount("/mcp", app=endpoint._asgi)  # pyright: ignore[reportPrivateUsage]


_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


@pytest.mark.asyncio
async def test_mcp_rejects_requests_without_credentials(mcp_app: Any) -> None:
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app), base_url="http://test"
    ) as client:
        response = await client.post("/mcp/", json=_INIT, headers=_HEADERS)

    assert response.status_code == 403
    assert "credentials" in response.text.lower()


@pytest.mark.asyncio
async def test_mcp_accepts_requests_with_basic_auth(mcp_app: Any) -> None:
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/mcp/", json=_INIT, headers={**_HEADERS, **_basic("660101-123", "pw")}
        )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_rejected_credentials_surface_as_tool_error(mcp_app: Any) -> None:
    """A bad Golf-ID/password yields a tool error, not a 500."""
    import httpx2
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    from golfkompis.mingolf import InvalidCredentials

    class _Rejecting:
        def login(self, *_args: object) -> None:
            raise InvalidCredentials("fel användarnamn eller lösenord")

    class _InertClient(httpx2.AsyncClient):
        def __init__(
            self,
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
            **_: Any,
        ) -> None:
            super().__init__(
                transport=httpx2.ASGITransport(app=mcp_app),
                headers=headers,
                timeout=timeout,
                auth=auth,
            )

    def inert_client(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **_: object,
    ) -> httpx2.AsyncClient:
        return _InertClient(headers=headers, timeout=timeout, auth=auth)

    with patch.object(mcp_server, "MinGolf", _Rejecting):
        transport = StreamableHttpTransport(
            "http://test/mcp/",
            headers={
                **_basic("660101-123", "wrong"),
                **_HEADERS,
            },
            httpx_client_factory=inert_client,
        )
        async with Client(transport) as client:
            result = await client.call_tool(
                "search_tee_times",
                {"tee_date": "2026-07-01", "clubs": ["Backa Säteri"]},
                raise_on_error=False,
            )

    assert result.is_error
    assert "rejected the credentials" in _text(result)


def _text(result: Any) -> str:
    return "".join(
        getattr(block, "text", "")
        for block in result.content  # pyright: ignore[reportAny]
    )
