"""MCP server for golfkompis — every tool forwards the caller's MinGolf credentials.

Two transports, one tool surface:

* **stdio** (local, ``uvx``): credentials come from ``MINGOLF_USERNAME`` /
  ``MINGOLF_PASSWORD`` (env or a ``.env`` in the cwd).
* **streamable HTTP** (mounted at ``/mcp/`` on the FastAPI app): credentials
  arrive on every request as ``Authorization: Basic base64(GolfID:password)``.

No database, no fastapi-users, no queue tables: a tool call logs in to MinGolf
with the credentials of that call and is cached per credential pair, so the
same account does not re-login on every request. Every tool is read-only —
booking and cancelling are deliberately not exposed.

Run standalone (stdio)::

    MINGOLF_USERNAME=YYMMDD-XXX MINGOLF_PASSWORD=... uvx golfkompis-mcp
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import threading
import time as _time
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from datetime import time as _time_of_day
from typing import TYPE_CHECKING, Any

import structlog

from golfkompis import smart_filters
from golfkompis.config import settings
from golfkompis.course import Courses, load_courses
from golfkompis.domain import Booking, Course, FriendOverview, Profile, Slot
from golfkompis.mingolf import InvalidCredentials, MinGolf

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastmcp import FastMCP

log = structlog.get_logger()  # pyright: ignore[reportAny]

# ── Session cache ───────────────────────────────────────────────────────────


@dataclass
class _Entry:
    client: MinGolf
    created_at: float
    lock: threading.Lock


class CredentialSessionCache:
    """TTL cache of MinGolf clients keyed by credential hash.

    A stdio MCP process lives for hours, so the MinGolf session is reused across
    tool calls instead of re-logging in every time. Entries expire after
    ``ttl_seconds`` and re-login transparently on the next call.

    Each entry owns a ``threading.Lock``: ``MinGolf`` wraps a
    ``requests.Session``, which is not thread-safe, and FastMCP dispatches sync
    tools on worker threads. Credential pairs never share a lock, so one account
    cannot block another.
    """

    def __init__(self, ttl_seconds: float, max_entries: int) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(username: str, password: str) -> str:
        return hashlib.sha256(f"{username}\0{password}".encode()).hexdigest()

    def _entry(self, username: str, password: str) -> _Entry:
        key = self._key(username, password)
        now = _time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and (now - entry.created_at) < self._ttl:
                return entry

        # Login outside the container lock so other credential pairs are free.
        client = MinGolf()
        client.login(username, password)

        with self._lock:
            self._evict_locked(now)
            entry = _Entry(client=client, created_at=now, lock=threading.Lock())
            self._entries[key] = entry
            return entry

    @contextmanager
    def session(self, username: str, password: str) -> Generator[MinGolf]:
        """Yield an authenticated client, serialised per credential pair."""
        entry = self._entry(username, password)
        with entry.lock:
            yield entry.client

    def _evict_locked(self, now: float) -> None:
        self._entries = {
            k: v for k, v in self._entries.items() if (now - v.created_at) < self._ttl
        }
        if self._entries and len(self._entries) >= self._max:
            oldest = min(self._entries, key=lambda k: self._entries[k].created_at)
            del self._entries[oldest]

    def close_all(self) -> None:
        """Close every cached session and clear the cache."""
        with self._lock:
            for entry in self._entries.values():
                entry.client.session.close()
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_cache: CredentialSessionCache | None = None
_cache_lock = threading.Lock()


def _session_cache() -> CredentialSessionCache:
    """Process-wide cache, built lazily from settings."""
    global _cache
    with _cache_lock:
        if _cache is None:
            _cache = CredentialSessionCache(
                ttl_seconds=settings.session_ttl_minutes * 60,
                max_entries=settings.session_cache_max,
            )
        return _cache


def close_session_cache() -> None:
    """Close cached MinGolf sessions and drop the cache."""
    global _cache
    with _cache_lock:
        if _cache is not None:
            _cache.close_all()
            _cache = None


# ── Credentials ─────────────────────────────────────────────────────────────


class MissingCredentialsError(ValueError):
    """No MinGolf credentials were present on the request."""


def basic_credentials(authorization: str) -> tuple[str, str] | None:
    """Decode ``Basic base64(GolfID:password)`` into ``(user, password)``."""
    scheme, _, payload = authorization.partition(" ")
    if scheme.lower() != "basic" or not payload.strip():
        return None
    try:
        decoded = base64.b64decode(payload.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    username, sep, password = decoded.partition(":")
    if not sep or not username or not password:
        return None
    return username, password


def _request_credentials() -> tuple[str, str] | None:
    """Credentials from the current HTTP request, if there is one.

    ``get_http_headers`` strips ``authorization`` by default (it is a credential
    header that must not be forwarded downstream), so it is requested
    explicitly. Returns ``None`` outside an HTTP request (stdio transport).
    """
    from fastmcp.server.dependencies import get_http_headers

    headers = get_http_headers(include={"authorization"})
    return basic_credentials(headers.get("authorization", ""))


def _resolve_credentials() -> tuple[str, str]:
    """Credentials for this call: per-request Basic auth, else env / .env."""
    creds = _request_credentials()
    if creds is not None:
        return creds
    if settings.mingolf_username and settings.mingolf_password:
        return settings.mingolf_username, settings.mingolf_password
    raise MissingCredentialsError(
        "No MinGolf credentials. On HTTP send "
        "`Authorization: Basic base64(<Golf-ID>:<password>)`; on stdio set "
        "MINGOLF_USERNAME and MINGOLF_PASSWORD."
    )


@contextmanager
def _client() -> Generator[MinGolf]:
    """Yield an authenticated MinGolf client for this call's credentials."""
    if settings.mock:
        from golfkompis.mock_client import get_mock_client

        yield get_mock_client()  # type: ignore[misc]
        return

    username, password = _resolve_credentials()
    try:
        with _session_cache().session(username, password) as client:
            yield client
    except InvalidCredentials as e:
        raise ValueError(f"MinGolf rejected the credentials: {e}") from e


# ── Catalogue helpers ───────────────────────────────────────────────────────


def _catalogue() -> Courses:
    return load_courses()


def normalize_name(name: str) -> str:
    """Casefold, strip diacritics and punctuation for fuzzy matching."""
    folded = name.casefold()
    for src, dst in (("å", "a"), ("ä", "a"), ("ö", "o"), ("é", "e")):
        folded = folded.replace(src, dst)
    out = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in folded)
    return " ".join(out.split())


def resolve_courses(queries: list[str]) -> tuple[list[Course], list[str]]:
    """Fuzzy-resolve club or course names to catalogue entries.

    A query matches when its normalized form is a substring of the normalized
    club or course name. Exact course-name matches win, then 18-hole courses,
    then alphabetical club name. Returns ``(matched, missing)``.
    """
    cat = _catalogue()
    picked: dict[str, Course] = {}
    missing: list[str] = []
    for query in queries:
        norm = normalize_name(query)
        if not norm:
            continue
        hits = [
            c
            for c in cat.courses
            if norm in normalize_name(c.ClubName)
            or norm in normalize_name(c.CourseName)
        ]
        if not hits:
            missing.append(query)
            continue
        hits.sort(
            key=lambda c: (
                0 if normalize_name(c.CourseName) == norm else 1,
                1 if c.IsNineHoleCourse else 0,
                c.ClubName,
            )
        )
        picked[hits[0].CourseID] = hits[0]
    return list(picked.values()), missing


def _parse_date(value: str | None, fallback: date) -> date:
    return date.fromisoformat(value) if value else fallback


def _parse_clock(value: str | None) -> _time_of_day | None:
    if not value:
        return None
    hours, _, minutes = value.partition(":")
    return _time_of_day(int(hours), int(minutes or 0))


# ── Tool implementations ────────────────────────────────────────────────────


def list_courses(search: str = "", only_18: bool = False) -> list[dict[str, Any]]:
    """Search the bundled Swedish golf course catalogue.

    Parameters
    ----------
    search:
        Optional substring to filter by club name, e.g. ``"Backa"``.
    only_18:
        Exclude 9-hole courses when True.

    Returns
    -------
    list[dict[str, Any]]
        Up to 50 entries: ``ClubName``, ``CourseName``, ``IsNineHoleCourse``
        and ``CourseID`` (the UUID that ``search_tee_times`` resolves names to).
    """
    cat = _catalogue()
    rows = cat.search(search, only_18=only_18) if search else cat.courses
    return [c.model_dump() for c in rows[:50]]


def search_tee_times(
    tee_date: str,
    clubs: list[str],
    start: str | None = None,
    stop: str | None = None,
    min_spots: int = 1,
) -> dict[str, Any]:
    """Search available tee times for a date at one or more courses.

    Parameters
    ----------
    tee_date:
        Calendar date to search, ``YYYY-MM-DD``.
    clubs:
        Club or course names, resolved fuzzily against the catalogue
        (diacritics-insensitive; see ``list_courses``).
    start:
        Earliest tee-off time in Stockholm local time, ``HH:MM``. Optional.
    stop:
        Latest tee-off time in Stockholm local time, ``HH:MM``. Optional.
    min_spots:
        Minimum available spots (party size). Defaults to 1.

    Returns
    -------
    dict[str, Any]
        ``courses`` (resolved names), ``slots`` (``id``, ``time`` in UTC,
        ``greenfee``, ``availableSlots``) and ``missing`` (unmatched queries).
    """
    day = date.fromisoformat(tee_date)
    matched, missing = resolve_courses(clubs)
    if not matched:
        raise ValueError(
            f"No courses matched: {', '.join(clubs)}. "
            "Use list_courses to see the catalogue."
        )

    with _client() as golf:
        schedules = golf.find_available_slots(matched, day)
    slots: list[Slot] = smart_filters.filter_schedules(
        schedules, _parse_clock(start), _parse_clock(stop), min_spots
    )
    return {
        "courses": [f"{c.CourseName} ({c.ClubName})" for c in matched],
        "slots": [
            {
                "id": s.id,
                "time": s.time,
                "greenfee": s.price.greenfee,
                "availableSlots": s.availablity.availableSlots,
            }
            for s in slots
        ],
        "missing": missing,
    }


def get_my_bookings(
    from_date: str | None = None, to_date: str | None = None
) -> list[dict[str, Any]]:
    """List the upcoming tee-time bookings of the MinGolf account.

    Parameters
    ----------
    from_date:
        Start of the range (inclusive), ``YYYY-MM-DD``. Defaults to today.
    to_date:
        End of the range (inclusive), ``YYYY-MM-DD``.
        Defaults to today + 10 weeks.

    Returns
    -------
    list[dict[str, Any]]
        Upcoming rounds: club, course, slot time and ``bookingId``.
    """
    today = date.today()
    start = _parse_date(from_date, today)
    end = _parse_date(to_date, today + timedelta(weeks=settings.default_range_weeks))
    if start > end:
        raise ValueError("`from_date` must not be later than `to_date`")

    with _client() as golf:
        bookings: list[Booking] = golf.fetch_bookings(start, end)
    return [b.model_dump() for b in bookings]


def get_history(
    from_date: str | None = None, to_date: str | None = None
) -> list[dict[str, Any]]:
    """List the played rounds of the MinGolf account.

    Parameters
    ----------
    from_date:
        Start of the range (inclusive), ``YYYY-MM-DD``.
        Defaults to today - 10 weeks.
    to_date:
        End of the range (inclusive), ``YYYY-MM-DD``. Defaults to today.

    Returns
    -------
    list[dict[str, Any]]
        Played rounds in the requested range.
    """
    today = date.today()
    start = _parse_date(
        from_date, today - timedelta(weeks=settings.default_range_weeks)
    )
    end = _parse_date(to_date, today)
    if start > end:
        raise ValueError("`from_date` must not be later than `to_date`")

    with _client() as golf:
        calendar = golf.fetch_calendar(start, end)
    return [b.model_dump() for b in calendar.playedRounds]


def get_profile() -> dict[str, Any]:
    """Fetch the MinGolf profile of the account (PII trimmed).

    Returns
    -------
    dict[str, Any]
        Golf-ID, name, home club, HCP and booking permissions. Email, birth
        date and session identifiers are deliberately omitted.
    """
    with _client() as golf:
        profile: Profile = golf.fetch_profile()
    return {
        "golfId": profile.golfId,
        "firstName": profile.firstName,
        "lastName": profile.lastName,
        "homeClubName": profile.homeClubName,
        "gender": profile.gender,
        "age": profile.age,
        "hcp": profile.hcp,
        "lowestHcp": profile.lowestHcp,
        "allowedToBook": profile.allowedToBook,
        "hasActiveMembership": profile.hasActiveMembership,
    }


def get_friends() -> dict[str, Any]:
    """List the MinGolf friends of the account.

    Returns
    -------
    dict[str, Any]
        ``friends`` (people you added) and ``reversedFriends`` (people who
        added you).
    """
    with _client() as golf:
        overview: FriendOverview = golf.fetch_friends()
    return overview.model_dump()


# ── Server assembly ─────────────────────────────────────────────────────────

TOOLS: tuple[Any, ...] = (
    list_courses,
    search_tee_times,
    get_my_bookings,
    get_history,
    get_profile,
    get_friends,
)

_TOOL_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

_INSTRUCTIONS = """Golfkompis exposes the MinGolf tee-time platform (Swedish golf clubs).

Start with list_courses to resolve a club name, then search_tee_times for a
date. get_my_bookings, get_history, get_profile and get_friends read the
MinGolf account.

All tools are READ-ONLY: booking and cancelling tee times are deliberately not
available here, so never promise to book or cancel. Credentials are forwarded
per request (HTTP: Authorization: Basic <Golf-ID>:<password>; stdio:
MINGOLF_USERNAME and MINGOLF_PASSWORD).
"""


def build_server() -> FastMCP:
    """Construct the FastMCP server with the six read-only tools."""
    from fastmcp import FastMCP

    mcp: FastMCP = FastMCP("golfkompis", instructions=_INSTRUCTIONS)
    for fn in TOOLS:
        mcp.tool(fn, annotations=_TOOL_ANNOTATIONS)  # type: ignore[arg-type]
    return mcp


# ── HTTP transport ──────────────────────────────────────────────────────────

_CREDENTIALS_HINT = (
    "MinGolf credentials required: send "
    "`Authorization: Basic base64(<Golf-ID>:<password>)`."
)


class _CredentialGate:
    """Reject requests without credentials using 403, not 401.

    A 401 makes MCP clients start an OAuth sign-in flow that cannot succeed
    here; 403 is terminal and readable in the client's error output.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            if not headers.get("authorization"):
                from starlette.responses import JSONResponse

                await JSONResponse({"detail": _CREDENTIALS_HINT}, status_code=403)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


class McpEndpoint:
    """The MCP ASGI app plus the lifespan it needs from its parent.

    ``fastmcp``'s HTTP app runs a task group that only lives inside its own
    lifespan; without it every request fails with "task group was not
    initialized". One instance must own both the mounted app and the lifespan,
    so create one endpoint and pass it to :meth:`mount` and :meth:`lifespan`.
    """

    def __init__(
        self, path: str = "/", stateless_http: bool = True, gate: bool = True
    ) -> None:
        self._http = build_server().http_app(path=path, stateless_http=stateless_http)
        self._asgi = _CredentialGate(self._http) if gate else self._http

    def mount(self, app: FastAPI, path: str = "/mcp") -> None:
        """Mount at *path*; must happen before any catch-all ``/`` route."""
        app.mount(path, self._asgi, name="mcp")

    @asynccontextmanager
    async def lifespan(self, parent: FastAPI) -> AsyncGenerator[None]:
        """Drive the MCP session manager for the parent app's lifetime."""
        async with self._http.lifespan(parent):
            yield


# ── stdio entry point ───────────────────────────────────────────────────────


def main() -> None:
    """Run the MCP server over stdio (``uvx golfkompis-mcp``)."""
    from golfkompis.logging import configure_logging

    # Logs go to stderr — stdout is the MCP stdio channel.
    configure_logging(json_output=False)
    build_server().run(show_banner=False, log_level="WARNING")


if __name__ == "__main__":
    main()
