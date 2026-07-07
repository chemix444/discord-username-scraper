#!/usr/bin/env python3
"""
Discord Username Scraper & Availability Checker
A powerful, feature-rich tool for generating random Discord usernames
and checking their availability using Discord's public unauthed endpoint.

Features:
- Random username generation (any length 2-32)
- Multiple generation strategies (pure random, wordlist, patterned)
- Concurrent checking with rate limit handling
- Proxy support (rotating)
- User-Agent rotation
- Resume support & deduplication
- Real-time progress with rich
- Webhook notifications for hits
- Comprehensive logging & stats
- Configurable delays, retries, character sets
- CLI menu with advanced options
- Export results (TXT, CSV, JSON)

WARNING: This tool interacts with Discord's public APIs.
Use responsibly. Excessive use may lead to IP blocks or account issues.
Respect rate limits. Recommended: max 3-5 threads and delays >0.7s

Endpoint used: https://discord.com/api/v9/unique-username/username-attempt-unauthed
"""

import os
import sys
import time
import random
import string
import json
import re
import csv
import logging
import argparse
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Optional, Tuple, Any
from pathlib import Path

import requests
import yaml
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TimeElapsedColumn, MofNCompleteColumn
from rich.panel import Panel
from rich.table import Table
from rich.prompt import Prompt, IntPrompt, Confirm
from rich import print as rprint
from rich.logging import RichHandler
from fake_useragent import UserAgent

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional; env vars still work without it
    pass

# ---------------- CONFIG & GLOBALS ----------------
console = Console()
BASE_DIR = Path(__file__).parent.resolve()
RESULTS_DIR = BASE_DIR / "results"
RESULTS_DIR.mkdir(exist_ok=True)

CONFIG_FILE = BASE_DIR / "config.yml"
PROXIES_FILE = BASE_DIR / "proxies.txt"
WORDLIST_FILE = BASE_DIR / "wordlist.txt"
TOKENS_FILE = BASE_DIR / "tokens.txt"
KNOWN_FILE = RESULTS_DIR / "known.txt"
AVAILABLE_FILE = RESULTS_DIR / "available_usernames.txt"
TAKEN_FILE = RESULTS_DIR / "taken_usernames.txt"
STATS_FILE = RESULTS_DIR / "stats.json"
LOG_FILE = BASE_DIR / "scraper.log"

# Discord endpoints for the pomelo (unique username) availability check.
# The unauthed endpoint is rate limited per-IP and very aggressively.
# The authed endpoint checks against per-account limits, so supplying a
# user token (or rotating a pool of tokens) gives far more headroom.
UNAUTHED_ENDPOINT = "https://discord.com/api/v9/unique-username/username-attempt-unauthed"
AUTHED_ENDPOINT = "https://discord.com/api/v9/users/@me/pomelo-attempt"
ME_ENDPOINT = "https://discord.com/api/v9/users/@me"

# Kept for backwards compatibility with older references.
DISCORD_ENDPOINT = UNAUTHED_ENDPOINT

# Discord username rules (2023+ pomelo system)
USERNAME_MIN = 2
USERNAME_MAX = 32
ALLOWED_CHARS = set(string.ascii_lowercase + string.digits + "._")

# Global state
config: Dict[str, Any] = {}
proxies: List[str] = []
wordlist: List[str] = []
known_usernames: set = set()
ua = UserAgent(fallback="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")

# Concurrency guards. Result files and the stats dict are touched from the
# progress-collection loop (main thread) while transient counters and the
# token pool are touched from worker threads, so they need their own locks.
stats_lock = threading.Lock()
file_lock = threading.Lock()

# One requests.Session per worker thread. Reusing a session keeps the
# underlying TCP/TLS connection alive across requests (HTTP keep-alive) instead
# of paying a fresh handshake per username, which is a big speed-up at scale.
_thread_local = threading.local()

def get_session() -> "requests.Session":
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
    return session

# Stats
stats = {
    "total_checked": 0,
    "available": 0,
    "taken": 0,
    "invalid": 0,
    "errors": 0,
    "rate_limits": 0,
    "start_time": None,
    "end_time": None,
}


class TokenPool:
    """Thread-safe rotating pool of Discord user tokens.

    Rotating tokens spreads requests across multiple accounts so each account's
    per-route rate limit is hit far less often. When a token is rate limited we
    put it on a short cooldown and hand out a different one; when a token turns
    out to be invalid (401) we drop it from rotation entirely.
    """

    def __init__(self, tokens: Optional[List[str]] = None):
        self._lock = threading.Lock()
        self._tokens: List[str] = []
        self._cooldown: Dict[str, float] = {}
        self._index = 0
        for t in tokens or []:
            self.add(t)

    def add(self, token: str):
        token = (token or "").strip()
        if token and token not in self._tokens:
            self._tokens.append(token)

    @property
    def tokens(self) -> List[str]:
        with self._lock:
            return list(self._tokens)

    def __len__(self) -> int:
        with self._lock:
            return len(self._tokens)

    def get(self) -> Optional[str]:
        """Return the next available (non-cooling) token, round-robin.

        If every token is cooling down, return the one whose cooldown expires
        soonest so the caller can wait on it rather than failing outright.
        """
        with self._lock:
            n = len(self._tokens)
            if n == 0:
                return None
            now = time.time()
            for _ in range(n):
                token = self._tokens[self._index % n]
                self._index += 1
                if self._cooldown.get(token, 0.0) <= now:
                    return token
            return min(self._tokens, key=lambda t: self._cooldown.get(t, 0.0))

    def cooldown(self, token: str, seconds: float):
        with self._lock:
            if token in self._tokens:
                self._cooldown[token] = time.time() + max(0.0, seconds)

    def invalidate(self, token: str):
        with self._lock:
            if token in self._tokens:
                self._tokens.remove(token)
            self._cooldown.pop(token, None)


token_pool = TokenPool()

# ---------------- LOGGING ----------------
def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
            RichHandler(console=console, rich_tracebacks=True, show_path=False)
        ]
    )
    return logging.getLogger("discord-scraper")

logger = setup_logging()

# ---------------- CONFIG LOADING ----------------
def load_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    global config
    default_config = {
        "threads": 5,
        "min_delay": 0.8,
        "max_delay": 1.5,
        "max_retries": 3,
        "default_min_length": 3,
        "default_max_length": 6,
        "default_count": 100,
        "use_letters": True,
        "use_digits": True,
        "use_underscore": True,
        "use_period": True,
        "save_available": True,
        "save_taken": False,
        "results_dir": "results",
        "log_file": "scraper.log",
        "webhook_url": "",
        "notify_on_available": True,
        "use_proxies": False,
        "rotate_user_agents": True,
        "resume_checks": True,
        "validate_usernames": True,
        "use_wordlist": False,
        "wordlist_path": "wordlist.txt",
        # Token authentication (for much higher rate limits)
        "use_token": False,          # master switch for authenticated checks
        "token": "",                 # single token (env DISCORD_TOKEN also works)
        "tokens_path": "tokens.txt", # optional file with one token per line
        "validate_tokens": True,     # verify tokens against /users/@me on startup
    }

    global CONFIG_FILE
    if config_path:
        CONFIG_FILE = Path(config_path).expanduser().resolve()

    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
            config = {**default_config, **loaded}
            logger.info(f"Loaded config from {CONFIG_FILE.name}")
        except Exception as e:
            logger.warning(f"Failed to load config: {e}. Using defaults.")
            config = default_config
    else:
        config = default_config
        save_config()

    # Ensure results dir
    global RESULTS_DIR
    RESULTS_DIR = BASE_DIR / config.get("results_dir", "results")
    RESULTS_DIR.mkdir(exist_ok=True)
    return config

def save_config():
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    except Exception as e:
        logger.error(f"Could not save config: {e}")

# ---------------- PROXY & HEADERS ----------------
def load_proxies():
    global proxies
    proxies = []
    if not PROXIES_FILE.exists():
        return
    try:
        with open(PROXIES_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    if not line.startswith("http"):
                        line = "http://" + line
                    proxies.append(line)
        logger.info(f"Loaded {len(proxies)} proxies")
    except Exception as e:
        logger.error(f"Failed to load proxies: {e}")

def get_proxy() -> Optional[Dict[str, str]]:
    if not config.get("use_proxies") or not proxies:
        return None
    proxy = random.choice(proxies)
    return {"http": proxy, "https": proxy}

def get_headers(token: Optional[str] = None) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": ua.random if config.get("rotate_user_agents") else "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Origin": "https://discord.com",
        "Referer": "https://discord.com/",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Super-Properties": "eyJvcyI6IldpbmRvd3MiLCJicm93c2VyIjoiQ2hyb21lIiwiZGV2aWNlIjoiIiwic3lzdGVtX2xvY2FsZSI6ImVuLVVTIiwiYnJvd3Nlcl91c2VyX2FnZW50IjoiTW96aWxsYS81LjAgKFdpbmRvd3MgTlQgMTAuMDsgV2luNjQ7IHg2NCkgQXBwbGVXZWJLaXQvNTM3LjM2IChLSFRNTCwgbGlrZSBHZWNrbykgQ2hyb21lLzEyNC4wLjAuMCBTYWZhcmkvNTM3LjM2IiwiYnJvd3Nlcl92ZXJzaW9uIjoiMTI0LjAuMC4wIiwib3NfdmVyc2lvbiI6IjEwIiwicmVmZXJyZXIiOiIiLCJyZWZlcnJpbmdfZG9tYWluIjoiIiwicmVmZXJyZXJfY3VycmVudCI6IiIsInJlZmVycmluZ19kb21haW5fY3VycmVudCI6IiIsInJlbGVhc2VfY2hhbm5lbCI6InN0YWJsZSIsImNsaWVudF9idWlsZF9udW1iZXIiOjI4NzE5OSwiY2xpZW50X2V2ZW50X3NvdXJjZSI6bnVsbH0=",
    }
    if token:
        headers["Authorization"] = token
    return headers

# ---------------- TOKEN AUTH ----------------
def _mask_token(token: str) -> str:
    """Return a safe-to-log fingerprint of a token (never the token itself)."""
    token = (token or "").strip()
    if len(token) <= 12:
        return "****"
    return f"{token[:6]}...{token[-4:]}"

def load_tokens():
    """Populate the global token pool from env, config, and the tokens file.

    Sources (all merged, de-duplicated):
      - DISCORD_TOKEN / DISCORD_TOKENS environment variables (comma separated)
      - config["token"]
      - the tokens file (one token per line, '#' comments allowed)
    """
    global token_pool
    token_pool = TokenPool()

    if not config.get("use_token"):
        return

    # Environment variables take precedence and are the safest place for secrets.
    for env_name in ("DISCORD_TOKEN", "DISCORD_TOKENS"):
        raw = os.environ.get(env_name, "")
        for part in raw.split(","):
            token_pool.add(part)

    # Single token from config.
    token_pool.add(config.get("token", ""))

    # Optional file with many tokens.
    tokens_path = BASE_DIR / config.get("tokens_path", "tokens.txt")
    if tokens_path.exists():
        try:
            with open(tokens_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        token_pool.add(line)
        except Exception as e:
            logger.error(f"Failed to load tokens file: {e}")

    count = len(token_pool)
    if count:
        logger.info(f"Loaded {count} Discord token(s) for authenticated checks")
    else:
        logger.warning("use_token is enabled but no tokens were found. Falling back to the unauthenticated endpoint.")

def validate_token(token: str) -> Optional[Dict[str, Any]]:
    """Return the account payload if the token is valid, else None."""
    try:
        resp = get_session().get(ME_ENDPOINT, headers=get_headers(token), proxies=get_proxy(), timeout=12)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 401:
            return None
        # Rate limited or transient error: don't discard the token over it.
        logger.debug(f"Token validation returned HTTP {resp.status_code}; keeping token.")
        return {"_unverified": True}
    except Exception as e:
        logger.debug(f"Token validation request failed: {e}")
        return {"_unverified": True}

def validate_all_tokens():
    """Check every token in the pool and drop the ones Discord rejects."""
    if not config.get("validate_tokens"):
        return
    tokens = token_pool.tokens
    if not tokens:
        return
    logger.info(f"Validating {len(tokens)} token(s)...")
    valid = 0
    for token in tokens:
        info = validate_token(token)
        if info is None:
            logger.warning(f"Token {_mask_token(token)} is invalid — removing from pool")
            token_pool.invalidate(token)
        else:
            valid += 1
            who = info.get("username") if isinstance(info, dict) else None
            if who:
                logger.info(f"Token {_mask_token(token)} OK (account: {who})")
    if valid == 0 and tokens:
        logger.warning("No valid tokens remain. Checks will use the unauthenticated endpoint.")

def using_tokens() -> bool:
    return bool(config.get("use_token")) and len(token_pool) > 0

# ---------------- WORDLIST & KNOWN ----------------
def load_wordlist():
    global wordlist
    wordlist = []
    path = BASE_DIR / config.get("wordlist_path", "wordlist.txt")
    if not path.exists():
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                w = line.strip().lower()
                if w and len(w) >= 2:
                    wordlist.append(w)
        logger.info(f"Loaded {len(wordlist)} words from wordlist")
    except Exception as e:
        logger.error(f"Failed to load wordlist: {e}")

def load_known():
    global known_usernames
    known_usernames = set()
    if not config.get("resume_checks"):
        return
    if KNOWN_FILE.exists():
        try:
            with open(KNOWN_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    u = line.strip().lower()
                    if u:
                        known_usernames.add(u)
            logger.info(f"Loaded {len(known_usernames)} previously checked usernames")
        except Exception as e:
            logger.error(f"Error loading known usernames: {e}")

def save_known(username: str):
    if config.get("resume_checks"):
        try:
            with file_lock:
                with open(KNOWN_FILE, "a", encoding="utf-8") as f:
                    f.write(username.lower() + "\n")
                known_usernames.add(username.lower())
        except Exception as e:
            logger.debug(f"Failed to save known: {e}")

# ---------------- USERNAME GENERATION ----------------
def is_valid_username(username: str) -> bool:
    if not username or not (USERNAME_MIN <= len(username) <= USERNAME_MAX):
        return False
    if not all(c in ALLOWED_CHARS for c in username):
        return False
    if ".." in username or "__" in username or "._" in username or "_." in username:
        return False
    if username[0] in "._" or username[-1] in "._":
        return False
    reserved = {"discord", "admin", "support", "system", "everyone", "here"}
    if username.lower() in reserved:
        return False
    return True

def generate_random_username(length: int) -> str:
    chars = ""
    if config.get("use_letters", True):
        chars += string.ascii_lowercase
    if config.get("use_digits", True):
        chars += string.digits
    if config.get("use_underscore", True):
        chars += "_"
    if config.get("use_period", True):
        chars += "."

    if not chars:
        chars = string.ascii_lowercase + string.digits

    username = "".join(random.choices(chars, k=length))

    attempts = 0
    while not is_valid_username(username) and attempts < 20:
        username = "".join(random.choices(chars, k=length))
        attempts += 1

    if username and username[0] in "._":
        username = random.choice(string.ascii_lowercase) + username[1:]
    if username and username[-1] in "._":
        username = username[:-1] + random.choice(string.ascii_lowercase + string.digits)

    return username.lower()

def generate_from_wordlist(length: Optional[int] = None) -> str:
    if not wordlist:
        return generate_random_username(length or random.randint(3, 8))

    word = random.choice(wordlist)
    suffix = ""

    if length:
        target = length - len(word)
        if target > 0:
            suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=target))
        else:
            word = word[:length-1]
    else:
        suffix_len = random.randint(0, 3)
        if suffix_len:
            suffix = "".join(random.choices(string.ascii_lowercase + string.digits + "_.", k=suffix_len))

    candidate = (word + suffix).lower()[:32]

    if len(candidate) < 2:
        return generate_random_username(4)

    if candidate[0] in "._":
        candidate = random.choice(string.ascii_lowercase) + candidate[1:]
    if candidate and candidate[-1] in "._":
        candidate = candidate[:-1] + random.choice(string.ascii_lowercase + string.digits)

    return candidate

def generate_patterned(length: int) -> str:
    patterns = [
        "{word}{num}",
        "{word}.{num}",
        "{word}_{num}",
        "{word}{let}{num}",
        "{word}.{word2}",
    ]
    pattern = random.choice(patterns)

    if not wordlist:
        return generate_random_username(length)

    word1 = random.choice(wordlist)
    word2 = random.choice(wordlist)
    num = str(random.randint(1, 999))
    let = random.choice(string.ascii_lowercase)

    candidate = pattern.format(word=word1, num=num, let=let, word2=word2)
    candidate = candidate[:length].lower()

    while len(candidate) < length:
        candidate += random.choice(string.ascii_lowercase + string.digits)

    return candidate[:length]

def generate_usernames(count: int, min_len: int = 3, max_len: int = 6,
                       strategy: str = "random") -> List[str]:
    usernames = set()
    max_attempts = count * 10
    attempts = 0

    while len(usernames) < count and attempts < max_attempts:
        attempts += 1
        length = random.randint(min_len, max_len)

        if strategy == "wordlist" and wordlist:
            u = generate_from_wordlist(length)
        elif strategy == "patterned":
            u = generate_patterned(length)
        else:
            u = generate_random_username(length)

        if config.get("validate_usernames") and not is_valid_username(u):
            continue
        if u in known_usernames:
            continue
        if u not in usernames:
            usernames.add(u.lower())

    return list(usernames)

# ---------------- DISCORD CHECK ----------------
def _retry_after_seconds(resp: "requests.Response", default: float = 1.5) -> float:
    """Extract the rate-limit backoff (seconds) from a 429 response."""
    try:
        return float(resp.json().get("retry_after", default))
    except Exception:
        pass
    header = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset-After")
    try:
        return float(header)
    except (TypeError, ValueError):
        return default

def check_username(username: str, attempt: int = 0) -> Dict[str, Any]:
    """Check a single username. Counting is done by save_result, not here, so
    that every outcome is tallied exactly once. Only the transient rate-limit
    counter is bumped here (under a lock) because retries happen in-flight."""

    if config.get("validate_usernames") and not is_valid_username(username):
        return {
            "username": username,
            "available": False,
            "status": "invalid",
            "message": "Invalid format per Discord rules",
            "taken": True,
        }

    token = token_pool.get() if using_tokens() else None
    endpoint = AUTHED_ENDPOINT if token else UNAUTHED_ENDPOINT
    headers = get_headers(token)
    proxy = get_proxy()
    payload = {"username": username}

    try:
        resp = get_session().post(
            endpoint,
            json=payload,
            headers=headers,
            proxies=proxy,
            timeout=12,
        )

        status = resp.status_code

        if status == 200:
            data = resp.json()
            taken = data.get("taken", True)
            available = not taken

            return {
                "username": username,
                "available": available,
                "status": "available" if available else "taken",
                "message": "Available!" if available else "Taken",
                "taken": taken,
                "authed": bool(token),
                "raw": data,
            }

        elif status == 401 and token:
            # Token was rejected. Drop it and retry (with the next token, or
            # unauthenticated if the pool is now empty).
            logger.warning(f"Token {_mask_token(token)} rejected (401) — removing from pool")
            token_pool.invalidate(token)
            if attempt < config.get("max_retries", 3):
                return check_username(username, attempt + 1)
            return {
                "username": username, "available": False, "status": "error",
                "message": "All tokens rejected (401)", "taken": True,
            }

        elif status == 429:
            with stats_lock:
                stats["rate_limits"] += 1
            retry_after = _retry_after_seconds(resp)
            if token:
                # Park this token so other threads pick a different one.
                token_pool.cooldown(token, retry_after)
            if attempt < config.get("max_retries", 3):
                # With more than one token available we can retry immediately on
                # a fresh token; otherwise wait out the backoff.
                if not (token and len(token_pool) > 1):
                    time.sleep(retry_after + random.uniform(0.3, 0.8))
                return check_username(username, attempt + 1)
            return {
                "username": username,
                "available": False,
                "status": "rate_limited",
                "message": "Rate limited after retries",
                "taken": True,
            }

        elif status == 400:
            try:
                msg = resp.json().get("message", "Invalid username")
            except Exception:
                msg = resp.text[:120]
            return {
                "username": username,
                "available": False,
                "status": "invalid",
                "message": msg,
                "taken": True,
            }

        elif status in (403, 503):
            return {
                "username": username,
                "available": False,
                "status": "blocked",
                "message": f"Access blocked (status {status}) - try a token, proxies, or a residential IP",
                "taken": True,
            }

        else:
            return {
                "username": username,
                "available": False,
                "status": "error",
                "message": f"HTTP {status}: {resp.text[:100]}",
                "taken": True,
            }

    except requests.exceptions.Timeout:
        return {"username": username, "available": False, "status": "timeout", "message": "Request timeout", "taken": True}
    except requests.exceptions.ConnectionError:
        return {"username": username, "available": False, "status": "connection", "message": "Connection error", "taken": True}
    except Exception as e:
        return {"username": username, "available": False, "status": "error", "message": str(e)[:80], "taken": True}

# ---------------- RESULTS & SAVING ----------------
def save_result(result: Dict[str, Any]):
    """Persist a single result and tally it exactly once.

    This is the one place stats counters (other than the transient rate-limit
    counter) are updated, so each outcome is counted a single time. Safe to call
    from worker threads: file writes and stats mutations are lock-protected.
    """
    username = result["username"]
    status = result.get("status", "taken")
    save_known(username)

    if result.get("available"):
        if config.get("save_available", True):
            with file_lock:
                with open(AVAILABLE_FILE, "a", encoding="utf-8") as f:
                    f.write(f"{username}\n")
        if config.get("notify_on_available") and config.get("webhook_url"):
            send_webhook(result)
    elif status == "taken":
        if config.get("save_taken", False):
            with file_lock:
                with open(TAKEN_FILE, "a", encoding="utf-8") as f:
                    f.write(f"{username}\n")

    with stats_lock:
        stats["total_checked"] += 1
        if result.get("available"):
            stats["available"] += 1
        elif status == "taken":
            stats["taken"] += 1
        elif status == "invalid":
            stats["invalid"] += 1
        else:
            # rate_limited / blocked / timeout / connection / error
            stats["errors"] += 1

def send_webhook(result: Dict[str, Any]):
    webhook = config.get("webhook_url")
    if not webhook:
        return
    try:
        payload = {
            "content": "",
            "embeds": [{
                "title": "✅ Discord Username Available!",
                "description": f"**`{result['username']}`** is available!",
                "color": 0x57F287,
                "timestamp": datetime.utcnow().isoformat(),
                "fields": [
                    {"name": "Length", "value": str(len(result['username'])), "inline": True},
                    {"name": "Status", "value": result.get("status", "available"), "inline": True},
                ],
                "footer": {"text": "Discord Username Scraper"}
            }]
        }
        requests.post(webhook, json=payload, timeout=8)
    except Exception as e:
        logger.warning(f"Webhook failed: {e}")

def export_results(results: List[Dict[str, Any]], format: str = "txt"):
    if not results:
        return

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = RESULTS_DIR / f"scrape_{timestamp}"

    if format == "txt":
        avail = [r["username"] for r in results if r.get("available")]
        if avail:
            with open(base.with_suffix(".available.txt"), "w") as f:
                f.write("\n".join(avail))

    elif format == "csv":
        with open(base.with_suffix(".csv"), "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["username", "available", "status", "message"])
            writer.writeheader()
            for r in results:
                writer.writerow({
                    "username": r["username"],
                    "available": r.get("available"),
                    "status": r.get("status"),
                    "message": r.get("message", "")
                })

    elif format == "json":
        with open(base.with_suffix(".json"), "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)

    console.print(f"[green]Results exported to {base}*[/green]")

# ---------------- CHECKING LOGIC ----------------
def _check_and_throttle(username: str) -> Dict[str, Any]:
    """Worker task: check one username, then self-throttle.

    The delay lives inside the worker (not the collection loop) so each thread
    paces its own request stream. With N threads and a delay D, throughput is
    roughly N/D checks per second instead of the pool being serialized behind a
    single sleep in the main thread. When tokens are in play you can safely set
    much smaller delays because the limits are per-account, not per-IP.
    """
    result = check_username(username)
    min_d = config.get("min_delay", 0.0) or 0.0
    max_d = config.get("max_delay", 0.0) or 0.0
    if max_d > 0:
        lo, hi = (min_d, max_d) if max_d >= min_d else (max_d, min_d)
        time.sleep(random.uniform(max(0.0, lo), hi))
    return result

def check_batch(usernames: List[str], max_workers: int = 5) -> List[Dict[str, Any]]:
    results = []

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("[cyan]Checking usernames...", total=len(usernames))

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_name = {executor.submit(_check_and_throttle, name): name for name in usernames}

            for future in as_completed(future_to_name):
                name = future_to_name[future]
                try:
                    res = future.result()
                    results.append(res)
                    save_result(res)

                    if res.get("available"):
                        rprint(f"[bold green]✓ AVAILABLE[/bold green]  [cyan]{res['username']}[/cyan]")
                    else:
                        color = "red" if res.get("status") == "taken" else "yellow"
                        rprint(f"[{color}]✗ {res.get('status', 'taken').upper()}[/{color}]  {res['username']} - {res.get('message', '')[:40]}")

                except Exception as e:
                    logger.error(f"Error checking {name}: {e}")
                    with stats_lock:
                        stats["errors"] += 1
                        stats["total_checked"] += 1

                progress.update(task, advance=1)

    return results

# ---------------- STATS & DISPLAY ----------------
def reset_stats():
    """Zero the counters and stamp the start time for a fresh run."""
    with stats_lock:
        stats.update({
            "total_checked": 0,
            "available": 0,
            "taken": 0,
            "invalid": 0,
            "errors": 0,
            "rate_limits": 0,
            "start_time": datetime.now(),
            "end_time": None,
        })

def print_stats(results: List[Dict[str, Any]] = None):
    stats["end_time"] = datetime.now()

    table = Table(title="📊 Scrape Summary", show_header=True, header_style="bold magenta")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="green")

    total = stats.get("total_checked", 0)
    avail = stats.get("available", 0)
    rate = (avail / total * 100) if total > 0 else 0

    table.add_row("Total Checked", str(total))
    table.add_row("Available", f"[bold green]{avail}[/bold green]")
    table.add_row("Taken", str(stats.get("taken", 0)))
    table.add_row("Invalid", str(stats.get("invalid", 0)))
    table.add_row("Rate Limits Hit", str(stats.get("rate_limits", 0)))
    table.add_row("Errors", str(stats.get("errors", 0)))
    table.add_row("Success Rate", f"{rate:.1f}%")
    table.add_row("Auth Mode", "Token" if using_tokens() else "Unauthenticated")

    if stats["start_time"] and stats["end_time"]:
        duration = (stats["end_time"] - stats["start_time"]).total_seconds()
        table.add_row("Duration", f"{duration:.1f}s")
        if duration > 0 and total > 0:
            table.add_row("Avg speed", f"{total / duration:.1f} checks/sec")

    console.print(table)

    if results and avail > 0:
        avail_names = [r["username"] for r in results if r.get("available")]
        console.print(Panel("\n".join(avail_names[:20]), title=f"🎉 {len(avail_names)} Available Hits (first 20)"))

def save_stats():
    try:
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2, default=str)
    except Exception:
        pass

# ---------------- CLI & MODES ----------------
def interactive_menu():
    console.rule("[bold cyan]Discord Username Scraper[/bold cyan]", style="cyan")
    console.print(Panel.fit(
        "[bold]1.[/bold] Generate + Check Random Usernames\n"
        "[bold]2.[/bold] Generate + Check using Wordlist\n"
        "[bold]3.[/bold] Generate + Check Patterned\n"
        "[bold]4.[/bold] Check from usernames.txt list\n"
        "[bold]5.[/bold] Check custom usernames (paste)\n"
        "[bold]6.[/bold] Settings / Config\n"
        "[bold]7.[/bold] View last stats\n"
        "[bold]0.[/bold] Exit",
        title="Main Menu", border_style="cyan"
    ))

    choice = Prompt.ask("Select option", choices=["0","1","2","3","4","5","6","7"], default="1")

    if choice == "0":
        console.print("[yellow]Goodbye![/yellow]")
        return False

    if choice == "6":
        edit_settings()
        return True
    if choice == "7":
        show_last_stats()
        return True

    if choice in ["1", "2", "3"]:
        min_len = IntPrompt.ask("Minimum username length", default=config["default_min_length"])
        max_len = IntPrompt.ask("Maximum username length", default=config["default_max_length"])
        count = IntPrompt.ask("How many usernames to generate & check?", default=config["default_count"])
        threads = IntPrompt.ask("Concurrency (threads)", default=config["threads"])

        if choice == "1":
            strategy = "random"
        elif choice == "2":
            strategy = "wordlist"
            if not wordlist:
                console.print("[yellow]Wordlist empty. Falling back to random.[/yellow]")
                strategy = "random"
        else:
            strategy = "patterned"

        usernames = generate_usernames(count, min_len, max_len, strategy)
        console.print(f"[green]Generated {len(usernames)} unique usernames[/green]")

    elif choice == "4":
        list_path = BASE_DIR / "usernames.txt"
        if not list_path.exists():
            console.print("[red]usernames.txt not found in project root.[/red]")
            return True
        with open(list_path, "r", encoding="utf-8") as f:
            usernames = [line.strip().lower() for line in f if line.strip()]
        usernames = [u for u in usernames if u not in known_usernames]
        threads = IntPrompt.ask("Concurrency (threads)", default=config["threads"])
        console.print(f"[green]Loaded {len(usernames)} usernames from list[/green]")

    elif choice == "5":
        console.print("[dim]Paste usernames (one per line). Press Ctrl+D (or Ctrl+Z) when done.[/dim]")
        usernames = []
        try:
            while True:
                line = input().strip().lower()
                if line:
                    usernames.append(line)
        except EOFError:
            pass
        usernames = [u for u in usernames if u not in known_usernames and is_valid_username(u)]
        threads = min(8, max(1, len(usernames) // 4 + 1))
        console.print(f"[green]Loaded {len(usernames)} valid usernames[/green]")

    else:
        return True

    if not usernames:
        console.print("[red]No usernames to check.[/red]")
        return True

    reset_stats()

    console.rule(f"[bold]Checking {len(usernames)} usernames[/bold]")

    results = check_batch(usernames, max_workers=threads)

    print_stats(results)

    if Confirm.ask("Export results?", default=True):
        fmt = Prompt.ask("Export format", choices=["txt", "csv", "json", "none"], default="txt")
        if fmt != "none":
            export_results(results, fmt)

    save_stats()
    console.print("[green]Done! Results saved to results/ folder.[/green]")
    return True

def edit_settings():
    global config
    console.print(Panel("Current Config", expand=False))
    for k, v in config.items():
        console.print(f"[cyan]{k}[/cyan]: {v}")

    # Token status summary
    if using_tokens():
        console.print(f"[green]Tokens loaded: {len(token_pool)} (authenticated checks active)[/green]")
    elif config.get("use_token"):
        console.print("[yellow]use_token is on but no valid tokens are loaded.[/yellow]")
    else:
        console.print("[dim]Token auth is off. Enable it for much higher rate limits.[/dim]")

    if Confirm.ask("Edit key values?", default=False):
        new_threads = IntPrompt.ask("Threads", default=config["threads"])
        new_min = float(Prompt.ask("Min delay (seconds)", default=str(config["min_delay"])))
        new_max = float(Prompt.ask("Max delay (seconds)", default=str(config["max_delay"])))
        use_proxy = Confirm.ask("Use proxies?", default=config.get("use_proxies", False))
        use_resume = Confirm.ask("Resume / skip known usernames?", default=config.get("resume_checks", True))
        webhook = Prompt.ask("Webhook URL (blank to disable)", default=config.get("webhook_url", ""))

        config.update({
            "threads": new_threads,
            "min_delay": new_min,
            "max_delay": new_max,
            "use_proxies": use_proxy,
            "resume_checks": use_resume,
            "webhook_url": webhook.strip(),
        })
        save_config()
        console.print("[green]Config updated and saved![/green]")

    if Confirm.ask("Configure Discord token authentication?", default=False):
        configure_tokens()

def configure_tokens():
    """Interactive token setup: toggle auth, paste a token, reload, validate."""
    console.print(Panel.fit(
        "Adding a Discord token uses the authenticated availability endpoint,\n"
        "which has far higher rate limits than the public one. You can supply\n"
        "tokens three ways (all merged):\n"
        "  • the [cyan]DISCORD_TOKEN[/cyan] env var (comma-separated for several)\n"
        "  • [cyan]token:[/cyan] in config.yml\n"
        "  • one token per line in [cyan]tokens.txt[/cyan]\n\n"
        "[red]Tokens are account credentials — never share or commit them.[/red]",
        title="Token Authentication", border_style="magenta"
    ))

    enable = Confirm.ask("Enable token authentication (use_token)?", default=config.get("use_token", False))
    config["use_token"] = enable

    if enable:
        pasted = Prompt.ask("Paste a token to save into tokens.txt (blank to skip)", default="").strip()
        if pasted:
            try:
                with open(TOKENS_FILE, "a", encoding="utf-8") as f:
                    f.write(pasted + "\n")
                console.print(f"[green]Saved token {_mask_token(pasted)} to tokens.txt[/green]")
            except Exception as e:
                console.print(f"[red]Could not write tokens.txt: {e}[/red]")

    save_config()
    load_tokens()
    validate_all_tokens()

    if using_tokens():
        console.print(f"[green]Active: {len(token_pool)} token(s). Authenticated checks enabled.[/green]")
    else:
        console.print("[yellow]No usable tokens loaded — checks will stay unauthenticated.[/yellow]")

def show_last_stats():
    if STATS_FILE.exists():
        try:
            with open(STATS_FILE) as f:
                old = json.load(f)
            console.print(Panel.fit(str(old), title="Last Run Stats"))
        except Exception:
            console.print("[red]Could not load stats file[/red]")
    else:
        console.print("[yellow]No previous stats found[/yellow]")

    if AVAILABLE_FILE.exists():
        with open(AVAILABLE_FILE) as f:
            avail = [line.strip() for line in f if line.strip()]
        if avail:
            console.print(f"[green]Total available ever found: {len(avail)}[/green]")
            console.print(", ".join(avail[-5:]))

# ---------------- CLI (non-interactive) ----------------
def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="discord-username-scraper",
        description="Generate and check Discord username availability. "
                    "Run with no arguments for the interactive menu, or pass "
                    "flags below to run headless (great for automation/cron).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    # What to check
    src = p.add_argument_group("what to check")
    src.add_argument("--count", type=int, help="generate and check this many usernames")
    src.add_argument("--strategy", choices=["random", "wordlist", "patterned"],
                     default="random", help="generation strategy")
    src.add_argument("--min-len", type=int, help="minimum generated length")
    src.add_argument("--max-len", type=int, help="maximum generated length")
    src.add_argument("--check", nargs="+", metavar="USERNAME",
                     help="check these specific usernames instead of generating")
    src.add_argument("--input", metavar="FILE",
                     help="check usernames listed one-per-line in FILE")

    # How to check
    how = p.add_argument_group("how to check")
    how.add_argument("--threads", type=int, help="number of concurrent workers")
    how.add_argument("--min-delay", type=float, help="minimum per-worker delay (seconds)")
    how.add_argument("--max-delay", type=float, help="maximum per-worker delay (seconds)")
    how.add_argument("--proxies", action="store_true", help="enable proxy rotation (proxies.txt)")

    # Token auth
    tok = p.add_argument_group("token authentication")
    tok.add_argument("--use-token", action="store_true",
                     help="use authenticated endpoint (needs a token)")
    tok.add_argument("--token", metavar="TOKEN",
                     help="a Discord token (implies --use-token)")
    tok.add_argument("--tokens-file", metavar="FILE", help="path to a token list file")
    tok.add_argument("--no-validate-tokens", action="store_true",
                     help="skip validating tokens on startup")

    # Output
    out = p.add_argument_group("output")
    out.add_argument("--export", choices=["txt", "csv", "json", "none"],
                     help="also export results in this format")
    out.add_argument("--webhook", metavar="URL", help="Discord webhook for available hits")
    out.add_argument("--config", metavar="FILE", help="path to a config file")
    out.add_argument("-q", "--quiet", action="store_true", help="reduce log verbosity")
    out.add_argument("-y", "--yes", action="store_true",
                     help="run non-interactively using config/flag defaults")
    return p

def apply_cli_overrides(args: argparse.Namespace):
    """Fold provided CLI flags into the live config (only when set)."""
    if args.threads is not None:
        config["threads"] = args.threads
    if args.min_delay is not None:
        config["min_delay"] = args.min_delay
    if args.max_delay is not None:
        config["max_delay"] = args.max_delay
    if args.min_len is not None:
        config["default_min_length"] = args.min_len
    if args.max_len is not None:
        config["default_max_length"] = args.max_len
    if args.proxies:
        config["use_proxies"] = True
    if args.webhook is not None:
        config["webhook_url"] = args.webhook
    if args.tokens_file is not None:
        config["tokens_path"] = args.tokens_file
    if args.no_validate_tokens:
        config["validate_tokens"] = False
    if args.token:
        config["token"] = args.token
        config["use_token"] = True
    if args.use_token:
        config["use_token"] = True

def is_headless(args: argparse.Namespace) -> bool:
    return bool(args.check or args.input or args.count is not None or args.yes)

def build_username_list(args: argparse.Namespace) -> List[str]:
    """Assemble the usernames to check for a headless run."""
    if args.check:
        cleaned = []
        for u in args.check:
            u = u.strip().lower()
            if not u:
                continue
            if config.get("validate_usernames") and not is_valid_username(u):
                logger.warning(f"Skipping invalid username: {u}")
                continue
            if u not in known_usernames:
                cleaned.append(u)
        return cleaned

    if args.input:
        path = Path(args.input).expanduser()
        if not path.exists():
            logger.error(f"Input file not found: {path}")
            return []
        with open(path, "r", encoding="utf-8") as f:
            names = [line.strip().lower() for line in f
                     if line.strip() and not line.strip().startswith("#")]
        return [u for u in names if u not in known_usernames]

    # Otherwise generate.
    count = args.count if args.count is not None else config.get("default_count", 100)
    min_len = config.get("default_min_length", 3)
    max_len = config.get("default_max_length", 6)
    strategy = args.strategy
    if strategy == "wordlist" and not wordlist:
        logger.warning("Wordlist empty; falling back to random generation.")
        strategy = "random"
    return generate_usernames(count, min_len, max_len, strategy)

def run_headless(args: argparse.Namespace) -> int:
    """Run a single check batch without any prompts. Returns an exit code."""
    threads = args.threads if args.threads is not None else config.get("threads", 5)
    usernames = build_username_list(args)

    if not usernames:
        console.print("[red]No usernames to check.[/red]")
        return 1

    console.rule(f"[bold]Checking {len(usernames)} usernames[/bold]")
    reset_stats()
    results = check_batch(usernames, max_workers=threads)
    print_stats(results)

    fmt = args.export
    if fmt and fmt != "none":
        export_results(results, fmt)

    save_stats()
    console.print("[green]Done! Results saved to results/ folder.[/green]")
    return 0

# ---------------- MAIN ENTRY ----------------
def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.quiet:
        logging.getLogger("discord-scraper").setLevel(logging.WARNING)

    load_config(args.config)
    apply_cli_overrides(args)
    load_proxies()
    load_wordlist()
    load_known()
    load_tokens()
    validate_all_tokens()

    if using_tokens():
        auth_line = (
            f"[green]Auth: {len(token_pool)} token(s)[/green] → "
            f"authenticated endpoint (higher rate limits)"
        )
        endpoint = AUTHED_ENDPOINT
    else:
        auth_line = "[yellow]Auth: none[/yellow] → public unauthenticated endpoint (aggressive IP rate limits)"
        endpoint = UNAUTHED_ENDPOINT

    console.print(Panel.fit(
        "[bold cyan]Discord Username Scraper[/bold cyan]\n"
        "Random generation + username availability checks\n"
        f"Endpoint: {endpoint}\n"
        f"{auth_line}\n\n"
        "[yellow]Tip:[/yellow] Add a Discord token (config.yml, tokens.txt, or DISCORD_TOKEN env)\n"
        "to raise rate limits. Rotate several tokens for even more headroom.",
        border_style="bright_blue"
    ))

    # Headless / automation mode: do the work and exit, no prompts.
    if is_headless(args):
        try:
            return run_headless(args)
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted by user. Saving progress...[/yellow]")
            save_stats()
            return 130

    # Ensure sample usernames.txt
    if not (BASE_DIR / "usernames.txt").exists():
        with open(BASE_DIR / "usernames.txt", "w") as f:
            f.write("# Put one username per line to check in bulk\nexampleuser\n")

    # Run interactive loop
    running = True
    while running:
        try:
            running = interactive_menu()
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted by user. Saving progress...[/yellow]")
            save_stats()
            break
        except Exception as e:
            logger.exception("Unexpected error in main loop")
            console.print(f"[red]Error: {e}[/red]")
            if not Confirm.ask("Continue anyway?", default=True):
                break

    console.print("[bold green]Session ended. Check results/ directory.[/bold green]")
    return 0

if __name__ == "__main__":
    sys.exit(main())
