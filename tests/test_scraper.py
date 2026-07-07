"""Offline tests for the Discord username scraper.

Every network call is mocked, so these never touch Discord. Runnable either
directly (`python tests/test_scraper.py`) or under pytest (`pytest -q`).
"""
import os
import random
import string
import sys
from pathlib import Path
from unittest import mock

# Make `import main` work regardless of where pytest is invoked from.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import main  # noqa: E402


def _base_config(**overrides):
    """A minimal config that keeps tests fast and side-effect free."""
    cfg = {
        "validate_usernames": True, "max_retries": 2,
        "use_token": False, "token": "", "tokens_path": "tokens.txt",
        "validate_tokens": False, "rotate_user_agents": False,
        "min_delay": 0, "max_delay": 0, "use_proxies": False,
        "resume_checks": False, "save_available": False, "save_taken": False,
        "notify_on_available": False, "webhook_url": "",
        "default_count": 10, "default_min_length": 3, "default_max_length": 6,
        "threads": 2,
        "use_letters": True, "use_digits": True,
        "use_underscore": True, "use_period": True,
    }
    cfg.update(overrides)
    main.config = cfg
    return cfg


class FakeResp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}
        self.text = str(self._body)

    def json(self):
        return self._body


def _patch_post(handler):
    """Patch the session POST used by check_username. `handler(url, headers, json)`
    must return a FakeResp."""
    def fake_post(self, url, json=None, headers=None, proxies=None, timeout=None):
        return handler(url, headers or {}, json or {})
    return mock.patch.object(main.requests.Session, "post", fake_post)


def _unique_username():
    return "t" + "".join(random.choices(string.ascii_lowercase, k=10))


# ---------------- TokenPool ----------------
def test_token_pool_rotation():
    pool = main.TokenPool(["a", "b", "c"])
    assert [pool.get() for _ in range(6)] == ["a", "b", "c", "a", "b", "c"]


def test_token_pool_cooldown_skip():
    pool = main.TokenPool(["a", "b"])
    pool.cooldown("a", 100)
    assert all(pool.get() == "b" for _ in range(5))


def test_token_pool_invalidate():
    pool = main.TokenPool(["a", "b"])
    pool.invalidate("a")
    assert pool.tokens == ["b"] and len(pool) == 1


def test_token_pool_dedup_and_strip():
    pool = main.TokenPool(["a", "a", " a ", "b"])
    assert pool.tokens == ["a", "b"]


def test_token_pool_all_cooling_returns_soonest():
    pool = main.TokenPool(["a", "b"])
    pool.cooldown("a", 1000)
    pool.cooldown("b", 5)
    assert pool.get() == "b"


def test_token_masking_never_leaks():
    assert main._mask_token("short") == "****"
    full = "MTA1OTgwNzI2MjM4NzY1NDMyMQ.Gabcde.tail"
    masked = main._mask_token(full)
    assert masked == f"{full[:6]}...{full[-4:]}"
    assert full not in masked


# ---------------- endpoint selection ----------------
def test_no_token_uses_unauthed_endpoint():
    _base_config(use_token=False)
    main.token_pool = main.TokenPool()
    seen = {}

    def handler(url, headers, body):
        seen["url"], seen["auth"] = url, headers.get("Authorization")
        return FakeResp(200, {"taken": False})

    with _patch_post(handler):
        res = main.check_username("coolname")
    assert seen["url"] == main.UNAUTHED_ENDPOINT
    assert seen["auth"] is None
    assert res["available"] is True and res["status"] == "available"


def test_token_uses_authed_endpoint_with_header():
    _base_config(use_token=True)
    main.token_pool = main.TokenPool(["tok_ABC123456789"])
    seen = {}

    def handler(url, headers, body):
        seen["url"], seen["auth"] = url, headers.get("Authorization")
        return FakeResp(200, {"taken": True})

    with _patch_post(handler):
        res = main.check_username("coolname")
    assert seen["url"] == main.AUTHED_ENDPOINT
    assert seen["auth"] == "tok_ABC123456789"
    assert res["available"] is False and res["status"] == "taken"


def test_401_drops_token_and_falls_back():
    _base_config(use_token=True)
    main.token_pool = main.TokenPool(["bad_token_123456"])
    urls = []

    def handler(url, headers, body):
        urls.append(url)
        if url == main.AUTHED_ENDPOINT:
            return FakeResp(401, {"message": "401: Unauthorized"})
        return FakeResp(200, {"taken": False})

    with _patch_post(handler):
        res = main.check_username("coolname")
    assert main.AUTHED_ENDPOINT in urls and main.UNAUTHED_ENDPOINT in urls
    assert len(main.token_pool) == 0
    assert res["available"] is True


def test_429_rotates_to_second_token():
    _base_config(use_token=True)
    main.token_pool = main.TokenPool(["tok_one_1234567", "tok_two_1234567"])
    used = []

    def handler(url, headers, body):
        auth = headers.get("Authorization")
        used.append(auth)
        if auth == "tok_one_1234567":
            return FakeResp(429, {"retry_after": 0.01})
        return FakeResp(200, {"taken": False})

    with _patch_post(handler):
        res = main.check_username("coolname")
    assert "tok_one_1234567" in used and "tok_two_1234567" in used
    assert res["available"] is True


# ---------------- stats accounting ----------------
def test_stats_counted_once_each():
    _base_config()
    main.token_pool = main.TokenPool()
    main.reset_stats()

    r_invalid = main.check_username("_bad.")  # fails local validation
    assert r_invalid["status"] == "invalid"
    main.save_result(r_invalid)
    main.save_result({"username": "x", "available": False, "status": "taken"})
    main.save_result({"username": "y", "available": True, "status": "available"})
    main.save_result({"username": "z", "available": False, "status": "error"})

    s = main.stats
    assert s["total_checked"] == 4
    assert s["available"] == 1
    assert s["taken"] == 1      # regression guard: invalid must NOT count here
    assert s["invalid"] == 1
    assert s["errors"] == 1


# ---------------- generation ----------------
def test_generation_produces_valid_usernames():
    _base_config()
    main.wordlist = ["nova", "shadow", "titan"]
    names = main.generate_usernames(50, 3, 8, "random")
    assert names and all(main.is_valid_username(n) for n in names)
    patterned = main.generate_usernames(30, 4, 12, "patterned")
    assert patterned and all(main.is_valid_username(n) for n in patterned)


# ---------------- CLI ----------------
def test_is_headless():
    parser = main.build_arg_parser()
    assert main.is_headless(parser.parse_args(["--count", "5"]))
    assert main.is_headless(parser.parse_args(["--check", "abc"]))
    assert main.is_headless(parser.parse_args(["--input", "f.txt"]))
    assert main.is_headless(parser.parse_args(["--yes"]))
    assert not main.is_headless(parser.parse_args([]))


def test_cli_overrides_apply():
    _base_config(use_token=False, token="")
    args = main.build_arg_parser().parse_args(
        ["--threads", "9", "--min-delay", "0.1", "--max-delay", "0.2",
         "--token", "cli_tok_1234567", "--proxies"])
    main.apply_cli_overrides(args)
    assert main.config["threads"] == 9
    assert main.config["min_delay"] == 0.1
    assert main.config["use_token"] is True
    assert main.config["token"] == "cli_tok_1234567"
    assert main.config["use_proxies"] is True


def test_build_username_list_filters_invalid_and_known():
    _base_config()
    main.known_usernames = {"already"}
    args = main.build_arg_parser().parse_args(
        ["--check", "GoodName", "_bad.", "already", "second"])
    names = main.build_username_list(args)
    assert "goodname" in names       # lowercased + kept
    assert "second" in names
    assert "_bad." not in names      # invalid dropped
    assert "already" not in names    # known dropped


def test_run_headless_end_to_end():
    _base_config()
    main.token_pool = main.TokenPool()
    main.known_usernames = set()
    u1, u2 = _unique_username(), _unique_username()
    calls = {"n": 0}

    def handler(url, headers, body):
        calls["n"] += 1
        name = body.get("username", "")
        return FakeResp(200, {"taken": name == u2})

    args = main.build_arg_parser().parse_args(
        ["--check", u1, u2, "--threads", "2", "--no-validate-tokens"])
    with _patch_post(handler):
        code = main.run_headless(args)
    assert code == 0
    assert calls["n"] == 2
    assert main.stats["total_checked"] == 2
    assert main.stats["available"] == 1
    assert main.stats["taken"] == 1


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS: {name}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"FAIL: {name}: {e!r}")
    print("\n" + ("ALL TESTS PASSED" if not failures else f"{failures} TEST(S) FAILED"))
    sys.exit(1 if failures else 0)
