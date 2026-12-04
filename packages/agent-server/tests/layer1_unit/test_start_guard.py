"""Unit tests for start_guard: start tokens, session caps, origin checks."""

from __future__ import annotations

import pytest

from start_guard import (
    MAX_TOKEN_TTL_SECONDS,
    SessionLimiter,
    StartTokenVerifier,
    _sign,
    bearer_token,
    is_origin_allowed,
    mint_start_token,
)

SECRET = "test-secret-with-enough-entropy"
NOW = 1_800_000_000.0


def test_minted_token_verifies_once():
    verifier = StartTokenVerifier(SECRET)
    token = mint_start_token(SECRET, ttl_seconds=60, now=NOW)

    assert verifier.verify(token, now=NOW + 1) is None
    assert verifier.verify(token, now=NOW + 2) == "already used"


def test_token_signed_with_another_secret_is_rejected():
    token = mint_start_token("some-other-secret", now=NOW)

    assert StartTokenVerifier(SECRET).verify(token, now=NOW) == "bad signature"


def test_tampered_expiry_is_rejected():
    version, expiry, nonce, signature = mint_start_token(SECRET, ttl_seconds=60, now=NOW).split(".")
    extended = ".".join([version, str(int(expiry) + 600), nonce, signature])

    assert StartTokenVerifier(SECRET).verify(extended, now=NOW) == "bad signature"


def test_expired_token_is_rejected():
    token = mint_start_token(SECRET, ttl_seconds=60, now=NOW)

    assert StartTokenVerifier(SECRET).verify(token, now=NOW + 61) == "expired"


def test_token_expiring_too_far_ahead_is_rejected():
    # A host minting its own tokens could pick any expiry; the verifier caps it.
    payload = f"v1.{int(NOW) + MAX_TOKEN_TTL_SECONDS + 60}.nonce"
    token = f"{payload}.{_sign(SECRET, payload)}"

    assert StartTokenVerifier(SECRET).verify(token, now=NOW) == "expiry too far in the future"


@pytest.mark.parametrize(
    "token",
    # "\xe9": header values are latin-1 decoded, and compare_digest raises
    # on non-ASCII str, so this must be rejected before the comparison.
    ["", "abc", "v1.1.2", "v2.1.2.3", "v1.x.y.z.w", "v1.soon.n.sig", "v1.1.n.\xe9"],
)
def test_malformed_tokens_are_rejected(token):
    assert StartTokenVerifier(SECRET).verify(token, now=NOW) == "malformed token"


def test_used_nonces_are_forgotten_after_expiry():
    verifier = StartTokenVerifier(SECRET)
    for i in range(5):
        assert (
            verifier.verify(mint_start_token(SECRET, ttl_seconds=30, now=NOW + i), now=NOW + i)
            is None
        )

    verifier.verify(mint_start_token(SECRET, ttl_seconds=30, now=NOW + 100), now=NOW + 100)

    assert len(verifier._used_nonces) == 1


def test_mint_rejects_empty_secret_and_out_of_range_ttl():
    with pytest.raises(ValueError):
        mint_start_token("")
    with pytest.raises(ValueError):
        mint_start_token(SECRET, ttl_seconds=0)
    with pytest.raises(ValueError):
        mint_start_token(SECRET, ttl_seconds=MAX_TOKEN_TTL_SECONDS + 1)


def test_concurrency_cap_counts_active_sessions():
    limiter = SessionLimiter(max_concurrent=2, max_starts_per_ip=0)

    assert limiter.check("1.1.1.1", active_sessions=1, now=0) is None
    assert limiter.check("1.1.1.1", active_sessions=2, now=0) == "concurrent"


def test_per_ip_cap_counts_only_recorded_starts_within_the_window():
    limiter = SessionLimiter(max_concurrent=0, max_starts_per_ip=2, window_seconds=60)
    limiter.record_start("1.1.1.1", now=0)
    limiter.record_start("1.1.1.1", now=10)

    assert limiter.check("1.1.1.1", active_sessions=0, now=20) == "per_ip"
    assert limiter.check("2.2.2.2", active_sessions=0, now=20) is None
    assert limiter.retry_after_seconds("1.1.1.1", now=20) == 41
    assert limiter.check("1.1.1.1", active_sessions=0, now=61) is None


def test_forgotten_start_frees_its_place_in_the_window():
    limiter = SessionLimiter(max_concurrent=0, max_starts_per_ip=1, window_seconds=60)
    started_at = limiter.record_start("1.1.1.1", now=0)
    limiter.forget_start("1.1.1.1", started_at)

    assert limiter.check("1.1.1.1", active_sessions=0, now=1) is None


def test_zero_disables_both_caps():
    limiter = SessionLimiter(max_concurrent=0, max_starts_per_ip=0)
    for t in range(100):
        limiter.record_start("1.1.1.1", now=t)

    assert limiter.check("1.1.1.1", active_sessions=1000, now=100) is None


def test_idle_ips_are_swept_from_memory():
    limiter = SessionLimiter(max_concurrent=0, max_starts_per_ip=5, window_seconds=60)
    for i in range(1100):
        limiter.record_start(f"10.0.{i // 256}.{i % 256}", now=0)

    limiter.record_start("192.0.2.1", now=1000)

    assert list(limiter._starts) == ["192.0.2.1"]


@pytest.mark.parametrize(
    ("origin", "allowed", "expected"),
    [
        (None, ["https://app.example.com"], True),
        ("https://app.example.com", ["https://app.example.com"], True),
        ("https://evil.example", ["https://app.example.com"], False),
        ("https://evil.example", ["*"], True),
    ],
)
def test_origin_check(origin, allowed, expected):
    assert is_origin_allowed(origin, allowed) is expected


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer abc.def", "abc.def"),
        ("bearer  abc ", "abc"),
        ("Basic abc", None),
        ("Bearer ", None),
        (None, None),
    ],
)
def test_bearer_token_parsing(header, expected):
    assert bearer_token(header) == expected
