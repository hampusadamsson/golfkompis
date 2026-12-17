"""Tests for the MCP server: credential parsing, session cache, tool surface."""

from __future__ import annotations

import base64
from unittest.mock import MagicMock, patch

import pytest

from golfkompis import mcp_server
from golfkompis.mcp_server import (
    CredentialSessionCache,
    MissingCredentialsError,
    basic_credentials,
    normalize_name,
    resolve_courses,
)

# Credential parsing


def test_basic_credentials_decodes_user_and_password() -> None:
    token = base64.b64encode(b"660101-123:hunter2").decode()
    assert basic_credentials(f"Basic {token}") == ("660101-123", "hunter2")


def test_basic_credentials_keeps_colons_in_password() -> None:
    token = base64.b64encode(b"660101-123:a:b:c").decode()
    assert basic_credentials(f"Basic {token}") == ("660101-123", "a:b:c")


@pytest.mark.parametrize(
    "header",
    [
        "",
        "Bearer abc",
        "Basic",
        "Basic !!!not-base64!!!",
        f"Basic {base64.b64encode(b'no-colon').decode()}",
        f"Basic {base64.b64encode(b':password').decode()}",
        f"Basic {base64.b64encode(b'user:').decode()}",
    ],
)
def test_basic_credentials_rejects_malformed(header: str) -> None:
    assert basic_credentials(header) is None


# Session cache


def _cache(ttl_seconds: float = 3600, max_entries: int = 8) -> CredentialSessionCache:
    return CredentialSessionCache(ttl_seconds=ttl_seconds, max_entries=max_entries)


def test_cache_logs_in_once_per_credential_pair() -> None:
    cache = _cache()
    logins: list[tuple[str, str]] = []

    def fake_login(self: MagicMock, user: str, password: str) -> None:
        logins.append((user, password))

    with patch.object(mcp_server, "MinGolf") as cls:
        cls.side_effect = MagicMock
        with patch.object(MagicMock, "login", fake_login, create=True):
            with cache.session("u", "p") as first:
                pass
            with cache.session("u", "p") as second:
                pass

    assert logins == [("u", "p")]
    assert first is second


def test_cache_separates_credential_pairs() -> None:
    cache = _cache()
    logins: list[str] = []

    with patch.object(mcp_server, "MinGolf") as cls:
        cls.side_effect = MagicMock

        def fake_login(self: MagicMock, user: str, password: str) -> None:
            logins.append(user)

        with patch.object(MagicMock, "login", fake_login, create=True):
            with cache.session("a", "p1"):
                pass
            with cache.session("b", "p2"):
                pass

    assert logins == ["a", "b"]
    assert len(cache) == 2


def test_cache_relogins_after_ttl() -> None:
    cache = _cache(ttl_seconds=0)
    logins: list[str] = []

    with patch.object(mcp_server, "MinGolf") as cls:
        cls.side_effect = MagicMock

        def fake_login(self: MagicMock, user: str, password: str) -> None:
            logins.append(user)

        with patch.object(MagicMock, "login", fake_login, create=True):
            with cache.session("u", "p"):
                pass
            with cache.session("u", "p"):
                pass

    assert len(logins) == 2


def test_close_all_closes_sessions() -> None:
    cache = _cache()
    with (
        patch.object(mcp_server, "MinGolf") as cls,
        patch.object(MagicMock, "login", MagicMock(), create=True),
        cache.session("u", "p"),
    ):
        cls.side_effect = MagicMock
    sessions = [e.client.session for e in cache._entries.values()]  # pyright: ignore[reportPrivateUsage]
    cache.close_all()
    for session in sessions:
        session.close.assert_called_once_with()  # type: ignore[attr-defined]
    assert len(cache) == 0


# Catalogue resolution


def test_normalize_folds_diacritics_and_punctuation() -> None:
    assert normalize_name("Backa Säteri IF") == "backa sateri if"
    assert normalize_name("  Halmstad   GK  ") == "halmstad gk"


def test_normalize_is_idempotent() -> None:
    assert normalize_name(normalize_name("Öijared")) == normalize_name("Öijared")


def testresolve_courses_matches_club_name_case_and_diacritics() -> None:
    matched, missing = resolve_courses(["backa sateri", "Nonexistent Golfklubb XYZ"])
    assert missing == ["Nonexistent Golfklubb XYZ"]
    assert len(matched) == 1
    assert "Backa" in matched[0].ClubName


def testresolve_courses_deduplicates_repeated_queries() -> None:
    matched, _ = resolve_courses(["Backa Säteri", "Backa Säteri"])
    assert len(matched) == 1


# Credential resolution


def test_resolve_credentials_requires_something_to_work_with() -> None:
    with (
        patch.object(mcp_server, "_request_credentials", return_value=None),
        patch.object(mcp_server.settings, "mingolf_username", ""),
        patch.object(mcp_server.settings, "mingolf_password", ""),
        pytest.raises(MissingCredentialsError),
    ):
        mcp_server._resolve_credentials()  # pyright: ignore[reportPrivateUsage]


def test_resolve_credentials_prefers_request_header() -> None:
    with (
        patch.object(
            mcp_server, "_request_credentials", return_value=("req-user", "req-pass")
        ),
        patch.object(mcp_server.settings, "mingolf_username", "env-user"),
        patch.object(mcp_server.settings, "mingolf_password", "env-pass"),
    ):
        assert mcp_server._resolve_credentials() == ("req-user", "req-pass")  # pyright: ignore[reportPrivateUsage]


def test_resolve_credentials_falls_back_to_env() -> None:
    with (
        patch.object(mcp_server, "_request_credentials", return_value=None),
        patch.object(mcp_server.settings, "mingolf_username", "env-user"),
        patch.object(mcp_server.settings, "mingolf_password", "env-pass"),
    ):
        assert mcp_server._resolve_credentials() == ("env-user", "env-pass")  # pyright: ignore[reportPrivateUsage]


# Tool surface


def test_tool_surface_is_read_only_and_has_no_booking_tools() -> None:
    from fastmcp import Client

    async def _run() -> list[str]:
        async with Client(mcp_server.build_server()) as client:
            return [t.name for t in await client.list_tools()]

    import asyncio

    names = asyncio.run(_run())
    assert names == [
        "list_courses",
        "search_tee_times",
        "get_my_bookings",
        "get_history",
        "get_profile",
        "get_friends",
    ]
    assert "book_teetime" not in names
    assert "cancel_booking" not in names


def test_list_courses_returns_catalogue_entries() -> None:
    rows = mcp_server.list_courses(search="Backa")
    assert rows
    assert {"ClubName", "CourseName", "CourseID"} <= set(rows[0])


def test_search_tee_times_rejects_unmatched_courses() -> None:
    with pytest.raises(ValueError, match="No courses matched"):
        mcp_server.search_tee_times("2026-07-01", ["Totally Bogus Golfklubb"])
