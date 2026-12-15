from soroka.security import (check_password_policy, hash_password, new_recovery_codes, use_recovery_code,
                             verify_password)


class _User:
    def __init__(self, hashes):
        self.recovery_codes = hashes


def test_password_policy_accepts_strong_password():
    assert check_password_policy("Tr0ub4dor&3-Horse", "anna@example.com") is None


def test_password_policy_rules():
    assert check_password_policy("Sh0rt!", None) == "password_too_short"
    assert check_password_policy("alllowercase123!", None) == "password_no_upper"
    assert check_password_policy("NoDigitsHere!!x", None) == "password_no_digit"
    assert check_password_policy("NoSymbols12345x", None) == "password_no_symbol"
    assert check_password_policy("Password2026!x", None) == "password_common"
    assert check_password_policy("Aaaa1111!!!!bb", None) == "password_repetitive"
    assert check_password_policy("Xy7!annasmith-q", "annasmith@example.com") == "password_contains_email"
    assert check_password_policy("Tr0ub4dor&3-Horse", None, current="Tr0ub4dor&3-Horse") == "password_reused"


def test_password_hash_roundtrip():
    h = hash_password("Tr0ub4dor&3-Horse")
    assert verify_password(h, "Tr0ub4dor&3-Horse")
    assert not verify_password(h, "wrong")
    assert not verify_password("not-a-hash", "x")


def test_recovery_code_is_single_use():
    codes, hashes = new_recovery_codes(3)
    u = _User(hashes)
    assert use_recovery_code(u, codes[1].upper())  # case does not matter
    assert len(u.recovery_codes) == 2
    assert not use_recovery_code(u, codes[1])


def test_bootstrap_refuses_default_and_weak_admin_passwords():
    from soroka.bootstrap import password_problem
    assert password_problem("", "admin@example.com") == "not_set"
    assert password_problem("change-me-admin", "admin@example.com") == "published_default"
    assert password_problem("abcdefghijklmnop", "admin@example.com") is not None
    assert password_problem("Tr0ub4dor&3-Horse", "admin@example.com") is None
