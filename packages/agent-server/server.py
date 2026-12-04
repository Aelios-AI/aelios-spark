"""AeliosSpark agent server — a minimal FastAPI host for the Pipecat voice agent.

The widget POSTs to ``/start`` with a session id and the host-app's tool
schema; this server provisions a Daily WebRTC room and kicks off the
agent loop in-process. No DB, no control-plane HTTP. All agent
configuration (prompt, persona, knowledge base) comes from
``aelios-spark.config.yaml`` on this machine.

Every accepted ``/start`` spends the operator's API credits, so it is
guarded before anything is created (see ``start_guard.py``): browser
origins outside ``AELIOS_SPARK_ALLOWED_ORIGINS`` are refused, a signed
start token is required when ``AELIOS_SPARK_START_SECRET`` is set, and
concurrent sessions and starts per IP are capped.

For production (autoscale, multi-tenant, hosted control plane), see
the managed Aelios AI offering at https://aeliosai.com.
"""

import argparse
import asyncio
import os
import sys
import uuid
from contextlib import asynccontextmanager

import aiohttp
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from pipecat.runner.types import DailyRunnerArguments, RunnerArguments

from start_guard import (
    SessionLimiter,
    StartTokenVerifier,
    bearer_token,
    is_origin_allowed,
)

_bot_module = None


def _get_bot_module():
    import importlib.util

    main_module = sys.modules["__main__"]
    if hasattr(main_module, "bot"):
        return main_module

    try:
        import bot
        return bot
    except ImportError:
        pass

    cwd = os.getcwd()
    for filename in os.listdir(cwd):
        if filename.endswith(".py") and filename != "server.py":
            try:
                module_name = filename[:-3]
                spec = importlib.util.spec_from_file_location(
                    module_name, os.path.join(cwd, filename)
                )
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if hasattr(module, "bot"):
                    return module
            except Exception as e:
                print(f"Error loading module {filename}: {e}")
                continue

    raise ImportError(
        "Could not find a 'bot' function. Make sure bot.py exposes one."
    )


def _preload_bot_module():
    global _bot_module
    if _bot_module is None:
        _bot_module = _get_bot_module()
    return _bot_module


_preload_bot_module()
load_dotenv(override=True)

MAXIMUM_SESSION_DURATION_MINUTES = int(
    os.getenv("MAXIMUM_SESSION_DURATION_MINUTES", "100")
)

# Daily rooms and meeting tokens outlive the longest allowed session by
# this margin, then Daily expires them even if cleanup never ran.
DAILY_ROOM_GRACE_MINUTES = 10


def _allowed_origins() -> list[str]:
    """Comma-separated list of origins (e.g. ``https://app.example.com``),
    or ``*`` for open dev mode. Default is ``*`` so localhost just works;
    set this explicitly in production. Enforced by CORS for browsers *and*
    checked server-side in ``/start``, because CORS alone does not stop a
    request from being processed."""
    return [
        o.strip()
        for o in os.getenv("AELIOS_SPARK_ALLOWED_ORIGINS", "*").split(",")
        if o.strip()
    ]


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning(f"{name}={raw!r} is not an integer; using default {default}")
        return default


ALLOWED_ORIGINS = _allowed_origins()


async def _mint_visitor_token(
    session: aiohttp.ClientSession, room_url: str, expiry_seconds: float
) -> str:
    """Meeting token for the widget. ``configure()`` mints the bot's token
    with owner rights; a visitor holding that one could eject the bot or
    change the room's settings, so the browser gets its own non-owner
    token."""
    from pipecat.transports.daily.utils import DailyRESTHelper

    helper = DailyRESTHelper(
        daily_api_key=os.getenv("DAILY_API_KEY", ""),
        daily_api_url=os.getenv("DAILY_API_URL", "https://api.daily.co/v1"),
        aiohttp_session=session,
    )
    return await helper.get_token(room_url, expiry_seconds, owner=False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.session = aiohttp.ClientSession()
    yield
    await app.state.session.close()


def create_server_app() -> FastAPI:
    allowed_origins = _allowed_origins()
    start_secret = os.getenv("AELIOS_SPARK_START_SECRET", "").strip()
    token_verifier = StartTokenVerifier(start_secret) if start_secret else None
    limiter = SessionLimiter(
        max_concurrent=_int_env("AELIOS_SPARK_MAX_CONCURRENT_SESSIONS", 10),
        max_starts_per_ip=_int_env("AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE", 5),
    )
    if token_verifier is None:
        logger.warning(
            "AELIOS_SPARK_START_SECRET is not set: anyone who can reach /start can "
            "start voice sessions billed to your API keys. Set it before exposing "
            "this server beyond localhost (see docs/configuration.md)."
        )

    app = FastAPI(lifespan=lifespan)
    # Running session tasks. Holding them here keeps a strong reference for
    # asyncio (which only keeps weak ones) and gives the concurrency cap its
    # count. ``pending_starts`` covers requests still creating their Daily
    # room, so a burst of parallel requests cannot all pass the cap.
    app.state.session_tasks = set()
    app.state.pending_starts = 0

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # Browsers hide non-safelisted response headers from cross-origin
        # JavaScript; the widget needs Retry-After to pace its retries.
        expose_headers=["Retry-After"],
    )

    @app.post("/start")
    async def start_agent(request: Request):
        """Start a AeliosSpark voice session.

        Expected POST body::

            {
                "createDailyRoom": true,
                "body": {
                    "session_uuid": "<uuid generated by widget>",
                    "tools": [ ... widget-supplied tool schemas ... ],
                    "language": "en",
                    "mode": "action"
                }
            }

        Headers: ``Authorization: Bearer <start token>`` when
        ``AELIOS_SPARK_START_SECRET`` is set.

        Room and meeting-token settings are decided here, not by the
        caller: ``dailyRoomProperties`` / ``dailyMeetingTokenProperties`` in
        the body are ignored, because they are applied with the operator's
        Daily key (room lifetime, recording, owner rights).
        """
        session_tasks: set[asyncio.Task] = app.state.session_tasks

        origin = request.headers.get("origin")
        if not is_origin_allowed(origin, allowed_origins):
            logger.warning(f"/start refused: origin {origin!r} is not allowed")
            return JSONResponse(content={"error": "origin not allowed"}, status_code=403)

        client_ip = request.client.host if request.client else "unknown"
        active = len(session_tasks) + app.state.pending_starts
        blocked_by = limiter.check(client_ip, active)
        if blocked_by is not None:
            retry_after = (
                limiter.retry_after_seconds(client_ip) if blocked_by == "per_ip" else 30
            )
            logger.warning(f"/start refused: {blocked_by} session cap reached ({client_ip})")
            return JSONResponse(
                content={"error": "too many sessions, try again later"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

        if token_verifier is not None:
            token = bearer_token(request.headers.get("authorization"))
            reason = "missing" if token is None else token_verifier.verify(token)
            if reason is not None:
                logger.warning(f"/start refused: start token {reason} ({client_ip})")
                return JSONResponse(
                    content={"error": "invalid or missing start token"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )

        # Reserve the slot before the first ``await`` so parallel requests
        # see each other in both caps. A start that then fails is taken
        # back out of the per-IP window below.
        started_at = limiter.record_start(client_ip)
        app.state.pending_starts += 1
        try:
            try:
                request_data = await request.json()
                logger.debug(f"Received request: {request_data}")
            except Exception as e:
                logger.error(f"Failed to parse request body: {e}")
                request_data = {}

            create_daily_room = request_data.get("createDailyRoom", False)
            body = request_data.get("body", {})
            if (
                "dailyRoomProperties" in request_data
                or "dailyMeetingTokenProperties" in request_data
            ):
                logger.info(
                    "/start: ignoring caller-supplied Daily room/token properties; "
                    "the server sets them"
                )

            # Mint a session_uuid if the widget didn't supply one.
            body.setdefault("session_uuid", str(uuid.uuid4()))

            result = None
            runner_args = None

            if create_daily_room or os.getenv("DAILY_SAMPLE_ROOM_URL"):
                from pipecat.runner.daily import configure

                lifetime_hours = (
                    MAXIMUM_SESSION_DURATION_MINUTES + DAILY_ROOM_GRACE_MINUTES
                ) / 60
                async with aiohttp.ClientSession() as session:
                    room_url, bot_token = await configure(
                        session,
                        room_exp_duration=lifetime_hours,
                        token_exp_duration=lifetime_hours,
                    )
                    visitor_token = await _mint_visitor_token(
                        session, room_url, lifetime_hours * 3600
                    )

                runner_args = DailyRunnerArguments(room_url=room_url, token=bot_token, body=body)
                result = {
                    "dailyRoom": room_url,
                    "dailyToken": visitor_token,
                    "sessionId": body["session_uuid"],
                }
            else:
                runner_args = RunnerArguments(body=body)

            async def run_and_cleanup():
                try:
                    bot_module = _get_bot_module()
                    await asyncio.wait_for(
                        bot_module.bot(runner_args),
                        timeout=MAXIMUM_SESSION_DURATION_MINUTES * 60,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        f"Session exceeded {MAXIMUM_SESSION_DURATION_MINUTES} minutes, terminating"
                    )
                except Exception as e:
                    logger.error(f"Bot error: {e}")

            logger.info("Starting bot in-process")
            bot_task = asyncio.create_task(run_and_cleanup())
            session_tasks.add(bot_task)
            bot_task.add_done_callback(session_tasks.discard)

            return result

        except Exception as e:
            logger.error(f"Error starting call: {e}")
            limiter.forget_start(client_ip, started_at)
            return JSONResponse(content={"error": str(e)}, status_code=500)
        finally:
            app.state.pending_starts -= 1

    return app


def main():
    parser = argparse.ArgumentParser(description="AeliosSpark agent server")
    parser.add_argument("--host", type=str, default="0.0.0.0")
    parser.add_argument("--port", type=int, default=3002)
    parser.add_argument("--verbose", "-v", action="count", default=0)

    args = parser.parse_args()

    print()
    print("🎙️  AeliosSpark agent server ready!")
    print(f"   → POST http://{args.host}:{args.port}/start to begin a session")
    print(f"   → Allowed origins: {', '.join(ALLOWED_ORIGINS)}")
    if os.getenv("AELIOS_SPARK_START_SECRET", "").strip():
        print("   → Start tokens: required")
    else:
        print("   → Start tokens: NOT required (open mode, set AELIOS_SPARK_START_SECRET)")
    print()

    app = create_server_app()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
