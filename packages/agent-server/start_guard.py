"""Access control for the agent server's ``/start`` endpoint: origin check,
signed single-use start tokens, and session caps. CORS alone does not stop
a request from being processed, and every accepted ``/start`` runs on the
operator's API keys. See "Securing the agent server" in
docs/configuration.md. Pure and clock-injectable, so it is unit-tested
without a server.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

TOKEN_VERSION = "v1"

# Upper bound on how far in the future a token may expire. Tokens are
# meant to be minted right before the widget calls /start, so a long
# lifetime only widens the window for a leaked token. A host that mints
# with a larger TTL gets its tokens rejected instead of silently honoured.
MAX_TOKEN_TTL_SECONDS = 15 * 60

# Suggested wait when every session slot is taken; sessions last minutes.
CONCURRENT_RETRY_AFTER_SECONDS = 30

# Once this many client IPs are tracked, acquire() sweeps out the ones
# whose window has fully elapsed, so visitors who never return do not
# accumulate.
_SWEEP_THRESHOLD = 1024


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def mint_start_token(secret: str, ttl_seconds: int = 60, now: Optional[float] = None) -> str:
    """Mint a start token for one ``/start`` call.

    Meant for the host application's backend, which hands the token to the
    widget through ``AeliosSpark.configure({ startToken })``. The format is
    ``v1.<expiry unix seconds>.<random nonce>.<hex HMAC-SHA256>``, where the
    HMAC covers ``v1.<expiry>.<nonce>``, so it can be reproduced in any
    language (see docs/configuration.md for a Node.js version).
    """
    if not secret:
        raise ValueError("mint_start_token: secret must not be empty")
    if not 0 < ttl_seconds <= MAX_TOKEN_TTL_SECONDS:
        raise ValueError(
            f"mint_start_token: ttl_seconds must be between 1 and {MAX_TOKEN_TTL_SECONDS}"
        )
    issued = time.time() if now is None else now
    payload = f"{TOKEN_VERSION}.{int(issued) + ttl_seconds}.{secrets.token_urlsafe(16)}"
    return f"{payload}.{_sign(secret, payload)}"


class StartTokenVerifier:
    """Verifies start tokens and remembers used nonces so each token starts
    at most one session.

    Used nonces are kept only until their token would have expired anyway,
    so memory is bounded by the number of tokens minted per
    ``MAX_TOKEN_TTL_SECONDS``.
    """

    def __init__(self, secret: str) -> None:
        if not secret:
            raise ValueError("StartTokenVerifier: secret must not be empty")
        self._secret = secret
        self._used_nonces: dict[str, int] = {}

    def verify(self, token: str, now: Optional[float] = None) -> Optional[str]:
        """Return ``None`` when the token is valid (and consume it), or a short
        reason string when it must be rejected. The reason is for server
        logs; callers should not echo it to the client."""
        current = time.time() if now is None else now
        parts = token.split(".")
        # isascii(): hmac.compare_digest raises on non-ASCII str, and header
        # values arrive latin-1 decoded, so any byte is possible here.
        if (
            not token.isascii()
            or len(parts) != 4
            or parts[0] != TOKEN_VERSION
            or not parts[1].isdigit()
        ):
            return "malformed token"
        version, expiry_raw, nonce, signature = parts
        expected = _sign(self._secret, f"{version}.{expiry_raw}.{nonce}")
        if not hmac.compare_digest(expected, signature):
            return "bad signature"
        expiry = int(expiry_raw)
        if expiry <= current:
            return "expired"
        if expiry - current > MAX_TOKEN_TTL_SECONDS:
            return "expiry too far in the future"

        self._used_nonces = {n: exp for n, exp in self._used_nonces.items() if exp > current}
        if nonce in self._used_nonces:
            return "already used"
        self._used_nonces[nonce] = expiry
        return None


@dataclass(frozen=True)
class Refusal:
    """Why ``SessionLimiter.acquire`` turned a start away."""

    cap: str  # "concurrent" or "per_ip"
    retry_after: int


class SessionLimiter:
    """Caps on how many voice sessions the server will run.

    ``max_concurrent`` bounds sessions holding a slot (from ``acquire`` until
    ``release``); ``max_starts_per_ip`` bounds starts per client IP within
    ``window_seconds``. A value of 0 disables that cap. A start released
    with ``failed=True`` is taken back out of its IP's window, so retries
    against a full server or a Daily outage don't lock a visitor out.
    """

    def __init__(
        self,
        max_concurrent: int,
        max_starts_per_ip: int,
        window_seconds: float = 60.0,
    ) -> None:
        self.max_concurrent = max_concurrent
        self.max_starts_per_ip = max_starts_per_ip
        self.window_seconds = window_seconds
        self.active = 0
        self._starts: dict[str, deque[float]] = {}

    def acquire(self, client_ip: str, now: Optional[float] = None) -> Optional[Refusal]:
        """Take a session slot and count the start against ``client_ip``,
        or return why not. Every successful call needs one ``release``."""
        current = time.monotonic() if now is None else now
        if self.max_concurrent > 0 and self.active >= self.max_concurrent:
            return Refusal("concurrent", CONCURRENT_RETRY_AFTER_SECONDS)
        if self.max_starts_per_ip > 0:
            if len(self._starts) >= _SWEEP_THRESHOLD:
                for ip in list(self._starts):
                    self._recent_starts(ip, current)
            starts = self._recent_starts(client_ip, current)
            if len(starts) >= self.max_starts_per_ip:
                return Refusal("per_ip", int(starts[0] + self.window_seconds - current) + 1)
            starts.append(current)
            self._starts[client_ip] = starts
        self.active += 1
        return None

    def release(self, client_ip: str, failed: bool = False) -> None:
        """Give the slot back; ``failed`` also uncounts the start."""
        self.active -= 1
        starts = self._starts.get(client_ip)
        if failed and starts:
            starts.pop()

    def _recent_starts(self, client_ip: str, now: float) -> deque[float]:
        starts = self._starts.get(client_ip, deque())
        while starts and starts[0] <= now - self.window_seconds:
            starts.popleft()
        if not starts:
            # Drop idle IPs so the map does not grow with every visitor.
            self._starts.pop(client_ip, None)
        return starts


def is_origin_allowed(origin: Optional[str], allowed_origins: list[str]) -> bool:
    """Server-side counterpart of the CORS allowlist. Requests without an
    ``Origin`` header come from non-browser clients; the start token is what
    authenticates those."""
    return origin is None or "*" in allowed_origins or origin in allowed_origins
