import base64

import bcrypt

from app.core.security import (
    create_email_verification_token,
    hash_otp_code,
    hash_password,
    hash_token,
    new_otp_code,
    new_session_token,
    verify_email_verification_token,
    verify_password,
)


def test_password_hash_roundtrip_uses_argon2():
    hashed = hash_password("correct-horse")

    assert hashed.startswith("$argon2")
    assert verify_password("correct-horse", hashed) == (True, None)
    assert verify_password("wrong-horse", hashed)[0] is False


def test_legacy_php_bcrypt_hash_verifies_and_requests_upgrade():
    # PHP's password_hash() emits the $2y$ prefix, which must keep working after the migration.
    legacy = bcrypt.hashpw(b"correct-horse", bcrypt.gensalt()).decode().replace("$2b$", "$2y$", 1)

    valid, upgraded = verify_password("correct-horse", legacy)

    assert valid is True
    assert upgraded is not None and upgraded.startswith("$argon2")


def test_otp_codes_are_six_digits():
    codes = {new_otp_code() for _ in range(200)}

    assert all(len(code) == 6 and code.isdigit() for code in codes)
    assert len(codes) > 150  # random, not a constant


def test_otp_hash_is_keyed_and_deterministic():
    assert hash_otp_code("123456") == hash_otp_code("123456")
    assert hash_otp_code("123456") != hash_otp_code("123457")
    assert hash_otp_code("123456") != hash_token("123456")


def test_session_tokens_are_unique_and_hash_to_fixed_length():
    first, second = new_session_token(), new_session_token()

    assert first != second
    assert len(hash_token(first)) == 64


def test_email_verification_token_roundtrip_and_tamper_detection():
    token = create_email_verification_token(7, "lan@example.com", "654321")
    email_of = {7: "lan@example.com"}.get

    assert verify_email_verification_token(token, email_of) == (7, hash_otp_code("654321"))
    payload, _, sig = token.partition(".")
    assert verify_email_verification_token(f"{payload}.{'0' * len(sig)}", email_of) is None
    assert verify_email_verification_token(f"tampered.{sig}", email_of) is None
    assert verify_email_verification_token("no-dot-at-all", email_of) is None


def test_email_verification_token_reveals_neither_code_nor_email():
    # The link travels through mail scanners, proxies and browser history; reading it must
    # not give away the code that also works when typed, or whose account it is.
    token = create_email_verification_token(7, "lan@example.com", "654321")
    payload = token.partition(".")[0]
    decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()

    assert "654321" not in decoded
    assert "lan@example.com" not in decoded


def test_email_verification_token_is_bound_to_the_current_email():
    token = create_email_verification_token(7, "lan@example.com", "654321")

    assert verify_email_verification_token(token, {7: "new@example.com"}.get) is None
    assert verify_email_verification_token(token, {}.get) is None
