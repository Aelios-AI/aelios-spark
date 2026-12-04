"""Tests for the /start endpoint's guards: origin check, start tokens,
session caps, and server-controlled Daily room settings.

Daily's ``configure`` and the bot are replaced with fakes, so no room is
created and no pipeline runs. A fake session stays "running" until the
test releases it, which lets the concurrency cap be observed.
"""

from __future__ import annotations

import asyncio

import aiohttp
import httpx
import pytest

import server
from start_guard import mint_start_token

SECRET = "endpoint-test-secret"


class FakeDaily:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.failing = False

    async def configure(self, session, **kwargs):
        if self.failing:
            raise RuntimeError("Daily API unavailable")
        self.calls.append(kwargs)
        return f"https://example.daily.co/room-{len(self.calls)}", "bot-owner-token"

    async def visitor_token(self, session, room_url, expiry_seconds):
        return "visitor-token"


class FakeBot:
    """Stands in for bot.py; each session runs until ``release()``."""

    def __init__(self) -> None:
        self.release_event = asyncio.Event()

    async def bot(self, runner_args) -> None:
        await self.release_event.wait()

    def release(self) -> None:
        self.release_event.set()


@pytest.fixture
def daily(monkeypatch):
    fake = FakeDaily()
    monkeypatch.setattr("pipecat.runner.daily.configure", fake.configure)
    monkeypatch.setattr(server, "_mint_visitor_token", fake.visitor_token)
    monkeypatch.setenv("DAILY_API_KEY", "daily-test-not-real")
    return fake


@pytest.fixture
def fake_bot(monkeypatch):
    fake = FakeBot()
    monkeypatch.setattr(server, "_get_bot_module", lambda: fake)
    yield fake
    fake.release()


@pytest.fixture
def make_client(monkeypatch, daily, fake_bot):
    """Build an app with the given env and return an async client for it."""
    apps = []

    def _make(**env: str) -> httpx.AsyncClient:
        for name in (
            "AELIOS_SPARK_ALLOWED_ORIGINS",
            "AELIOS_SPARK_START_SECRET",
            "AELIOS_SPARK_MAX_CONCURRENT_SESSIONS",
            "AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE",
        ):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        app = server.create_server_app()
        apps.append(app)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    yield _make
    for app in apps:
        for task in list(app.state.session_tasks):
            task.cancel()


def start_body(**extra) -> dict:
    return {
        "createDailyRoom": True,
        "body": {"session_uuid": "s-1", "tools": [], "language": "en", "mode": "action"},
        **extra,
    }


async def test_open_mode_starts_a_session(make_client, daily):
    async with make_client() as client:
        response = await client.post("/start", json=start_body())

    assert response.status_code == 200
    assert response.json()["dailyRoom"] == "https://example.daily.co/room-1"
    # The browser gets its own non-owner token, never the bot's owner token.
    assert response.json()["dailyToken"] == "visitor-token"
    assert len(daily.calls) == 1


async def test_failed_starts_do_not_use_up_the_per_ip_allowance(make_client, daily):
    async with make_client(AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE="1") as client:
        daily.failing = True
        failed = await client.post("/start", json=start_body())
        daily.failing = False
        retried = await client.post("/start", json=start_body())

    assert failed.status_code == 500
    assert retried.status_code == 200


async def test_retry_after_is_readable_by_the_widget(make_client):
    async with make_client(
        AELIOS_SPARK_ALLOWED_ORIGINS="https://app.example.com",
        AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE="1",
    ) as client:
        headers = {"Origin": "https://app.example.com"}
        await client.post("/start", json=start_body(), headers=headers)
        limited = await client.post("/start", json=start_body(), headers=headers)

    assert limited.status_code == 429
    assert "retry-after" in limited.headers["Access-Control-Expose-Headers"].lower()


async def test_caller_supplied_daily_properties_are_ignored(make_client, daily):
    async with make_client() as client:
        response = await client.post(
            "/start",
            json=start_body(
                dailyRoomProperties={"exp": 4102444800, "enable_recording": "cloud"},
                dailyMeetingTokenProperties={"is_owner": True, "exp": 4102444800},
            ),
        )

    assert response.status_code == 200
    call = daily.calls[0]
    assert "room_properties" not in call and "token_properties" not in call
    expected_hours = (
        server.MAXIMUM_SESSION_DURATION_MINUTES + server.DAILY_ROOM_GRACE_MINUTES
    ) / 60
    assert call["room_exp_duration"] == pytest.approx(expected_hours)
    assert call["token_exp_duration"] == pytest.approx(expected_hours)


@pytest.mark.parametrize("content_type", ["application/json", "text/plain"])
async def test_disallowed_origin_is_refused_before_anything_is_created(
    make_client, daily, content_type
):
    # text/plain is what a page on another site can send without a CORS
    # preflight; it must be refused server-side, not only by the browser.
    async with make_client(AELIOS_SPARK_ALLOWED_ORIGINS="https://app.example.com") as client:
        response = await client.post(
            "/start",
            content=httpx.Request("POST", "/", json=start_body()).content,
            headers={"Origin": "https://evil.example", "Content-Type": content_type},
        )

    assert response.status_code == 403
    assert daily.calls == []


async def test_allowed_origin_is_accepted(make_client):
    async with make_client(AELIOS_SPARK_ALLOWED_ORIGINS="https://app.example.com") as client:
        response = await client.post(
            "/start", json=start_body(), headers={"Origin": "https://app.example.com"}
        )

    assert response.status_code == 200


async def test_start_secret_requires_a_valid_single_use_token(make_client, daily):
    async with make_client(AELIOS_SPARK_START_SECRET=SECRET) as client:
        missing = await client.post("/start", json=start_body())
        forged = await client.post(
            "/start",
            json=start_body(),
            headers={"Authorization": f"Bearer {mint_start_token('wrong-secret')}"},
        )
        token = mint_start_token(SECRET)
        accepted = await client.post(
            "/start", json=start_body(), headers={"Authorization": f"Bearer {token}"}
        )
        replayed = await client.post(
            "/start", json=start_body(), headers={"Authorization": f"Bearer {token}"}
        )

    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    assert forged.status_code == 401
    assert accepted.status_code == 200
    assert replayed.status_code == 401
    assert len(daily.calls) == 1


async def test_concurrency_cap_returns_429_until_a_session_ends(make_client, fake_bot):
    async with make_client(
        AELIOS_SPARK_MAX_CONCURRENT_SESSIONS="1",
        AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE="0",
    ) as client:
        first = await client.post("/start", json=start_body())
        second = await client.post("/start", json=start_body())

        fake_bot.release()
        for _ in range(50):
            if not client._transport.app.state.session_tasks:
                break
            await asyncio.sleep(0.01)
        fake_bot.release_event = asyncio.Event()
        third = await client.post("/start", json=start_body())

    assert first.status_code == 200
    assert second.status_code == 429
    assert int(second.headers["Retry-After"]) > 0
    assert third.status_code == 200


async def test_per_ip_cap_returns_429_with_retry_after(make_client, daily):
    async with make_client(
        AELIOS_SPARK_MAX_CONCURRENT_SESSIONS="0",
        AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE="2",
    ) as client:
        statuses = [(await client.post("/start", json=start_body())) for _ in range(3)]

    assert [r.status_code for r in statuses] == [200, 200, 429]
    assert 0 < int(statuses[2].headers["Retry-After"]) <= 61
    assert len(daily.calls) == 2


async def test_parallel_burst_cannot_exceed_the_concurrency_cap(make_client, daily):
    async with make_client(
        AELIOS_SPARK_MAX_CONCURRENT_SESSIONS="3",
        AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE="0",
    ) as client:
        responses = await asyncio.gather(
            *(client.post("/start", json=start_body()) for _ in range(10))
        )

    assert sorted(r.status_code for r in responses) == [200] * 3 + [429] * 7
    assert len(daily.calls) == 3


async def test_finished_sessions_are_removed_from_tracking(make_client, fake_bot):
    async with make_client() as client:
        await client.post("/start", json=start_body())
        app = client._transport.app
        assert len(app.state.session_tasks) == 1

        fake_bot.release()
        for _ in range(50):
            if not app.state.session_tasks:
                break
            await asyncio.sleep(0.01)

    assert app.state.session_tasks == set()


async def test_visitor_token_is_minted_without_owner_rights(monkeypatch):
    seen = {}

    async def fake_get_token(
        self, room_url, expiry_time=3600, eject_at_token_exp=False, owner=True, params=None
    ):
        seen.update(room_url=room_url, owner=owner)
        return "token"

    monkeypatch.setattr("pipecat.transports.daily.utils.DailyRESTHelper.get_token", fake_get_token)
    async with aiohttp.ClientSession() as session:
        token = await server._mint_visitor_token(session, "https://x.daily.co/room", 60)

    assert token == "token"
    assert seen == {"room_url": "https://x.daily.co/room", "owner": False}
