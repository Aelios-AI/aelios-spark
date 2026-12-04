"""Access control for the agent server's ``/start`` endpoint.

Every accepted ``/start`` creates a Daily room and runs a voice session
billed to the operator's OpenAI, Daily, Deepgram and Cartesia keys, so the
endpoint needs more than CORS. CORS only decides whether a *browser* lets
page JavaScript read the response: any non-browser client can call
``/start`` directly, and a browser on any origin can still send a "simple"
``text/plain`` POST without a preflight. This module holds the three
checks ``server.py`` applies before spending anything:

- ``is_origin_allowed`` refuses browser requests from origins outside
  ``AELIOS_SPARK_ALLOWED_ORIGINS`` on the server side, not only in CORS
  headers.
- ``StartTokenVerifier`` checks short-lived, single-use start tokens that
  the host application's backend mints with a secret shared with this
  server (``mint_start_token``). Only a backend that knows the secret can
  mint them, so they work as authentication even though the widget runs in
  an untrusted browser.
- ``SessionLimiter`` caps concurrent sessions and accepted starts per
  client IP, which bounds the damage of a leaked token or an open
  deployment.

Everything here is pure and clock-injectable so it can be unit-tested
without a server.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from typing import Optional

TOKEN_VERSION = "v1"

# Upper bound on how far in the future a token may expire. Tokens are
# meant to be minted right before the widget calls /start, so a long
# lifetime only widens the window for a leaked token. A host that mints
# with a larger TTL gets its tokens rejected instead of silently honoured.
MAX_TOKEN_TTL_SECONDS = 15 * 60

DEFAULT_TOKEN_TTL_SECONDS = 60

# Once this many client IPs are tracked, record_start sweeps out the ones
# whose window has fully elapsed, so visitors who never return do not
# accumulate.
_SWEEP_THRESHOLD = 1024


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def mint_start_token(
    secret: str,
    ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    now: Optional[float] = None,
) -> str:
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

        self._forget_expired(current)
        if nonce in self._used_nonces:
            return "already used"
        self._used_nonces[nonce] = expiry
        return None

    def _forget_expired(self, now: float) -> None:
        expired = [n for n, exp in self._used_nonces.items() if exp <= now]
        for nonce in expired:
            del self._used_nonces[nonce]


class SessionLimiter:
    """Caps on how many voice sessions the server will run.

    ``max_concurrent`` bounds simultaneous sessions (each holds a Daily room
    and a live pipeline); ``max_starts_per_ip`` bounds accepted starts per
    client IP within ``window_seconds``. A value of 0 disables that cap.
    Only *accepted* starts count toward the per-IP window, so a widget
    retrying against a full server does not lock its own visitor out.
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
        self._starts: dict[str, deque[float]] = {}

    def check(
        self, client_ip: str, active_sessions: int, now: Optional[float] = None
    ) -> Optional[str]:
        """Return ``None`` if a new session may start, or the name of the cap
        that blocks it (``"concurrent"`` or ``"per_ip"``)."""
        current = time.monotonic() if now is None else now
        if self.max_concurrent > 0 and active_sessions >= self.max_concurrent:
            return "concurrent"
        if self.max_starts_per_ip > 0:
            starts = self._recent_starts(client_ip, current)
            if len(starts) >= self.max_starts_per_ip:
                return "per_ip"
        return None

    def record_start(self, client_ip: str, now: Optional[float] = None) -> float:
        """Count a start against ``client_ip``'s window. Returns its
        timestamp, for ``forget_start`` if the start then fails."""
        current = time.monotonic() if now is None else now
        if self.max_starts_per_ip <= 0:
            return current
        if len(self._starts) >= _SWEEP_THRESHOLD:
            self._sweep(current)
        starts = self._recent_starts(client_ip, current)
        starts.append(current)
        self._starts[client_ip] = starts
        return current

    def forget_start(self, client_ip: str, started_at: float) -> None:
        """Take back a recorded start that did not produce a session, so a
        backend outage does not use up the visitor's allowance."""
        starts = self._starts.get(client_ip)
        if starts and started_at in starts:
            starts.remove(started_at)

    def retry_after_seconds(self, client_ip: str, now: Optional[float] = None) -> int:
        """Seconds until the oldest start in this IP's window ages out."""
        current = time.monotonic() if now is None else now
        starts = self._recent_starts(client_ip, current)
        if not starts:
            return 1
        return max(1, int(starts[0] + self.window_seconds - current) + 1)

    def _recent_starts(self, client_ip: str, now: float) -> deque[float]:
        starts = self._starts.get(client_ip, deque())
        while starts and starts[0] <= now - self.window_seconds:
            starts.popleft()
        if not starts:
            # Drop idle IPs so the map does not grow with every visitor.
            self._starts.pop(client_ip, None)
        return starts

    def _sweep(self, now: float) -> None:
        for client_ip in list(self._starts):
            self._recent_starts(client_ip, now)


def is_origin_allowed(origin: Optional[str], allowed_origins: list[str]) -> bool:
    """Server-side counterpart of the CORS allowlist.

    Requests without an ``Origin`` header come from non-browser clients or
    same-origin navigations; the start token (when configured) is what
    authenticates those. ``"*"`` in the list keeps the open dev default.
    """
    if origin is None or "*" in allowed_origins:
        return True
    return origin in allowed_origins


def bearer_token(authorization_header: Optional[str]) -> Optional[str]:
    """Extract the token from an ``Authorization: Bearer <token>`` header."""
    if not authorization_header:
        return None
    scheme, _, value = authorization_header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()
