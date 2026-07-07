# Discord Username Scraper

A tool that **randomly generates** Discord usernames of any length (2–32 characters) and **checks** their availability in real-time against Discord's username availability API.

## ✨ Features

- **Random Generation** of usernames of any character length
- **Multiple Generation Strategies**
  - Pure random (letters + digits + symbols)
  - Wordlist-based (smart + suffixes)
  - Patterned (e.g. `word123`, `word.word`, `word_word`)
- **Token authentication** — use one or more Discord tokens for far higher rate limits
- **Interactive menu _or_ headless CLI** — full argparse flags for automation/cron
- **Concurrent checking** with `ThreadPoolExecutor` (per-thread throttling)
- **Connection pooling** — one keep-alive `requests.Session` per worker thread
- **Rate limit handling** — automatic retries, jitter, and per-token cooldowns
- **Proxy support** (rotating)
- **User-Agent rotation**
- **Resume support** — skips usernames already checked
- **Validation** against Discord's username rules
- **Rich CLI** — progress bars, colored output
- **Webhook notifications** for available usernames
- **Export formats**: TXT, CSV, JSON
- **Logging** + persistent stats
- Fully configurable via `config.yml`

## 📡 API Endpoints Used

Availability is checked with Discord's pomelo (unique username) endpoint. The
tool automatically picks the right one based on whether you've supplied a token:

| Mode | Endpoint | Rate limit |
| --- | --- | --- |
| **Unauthenticated** (default) | `POST /api/v9/unique-username/username-attempt-unauthed` | Per-IP, very aggressive |
| **Authenticated** (token set) | `POST /api/v9/users/@me/pomelo-attempt` | Per-account, much higher |

Both return the same shape:
```json
{ "taken": false }   // ✅ Available
{ "taken": true }    // ❌ Taken
```

The `pomelo-attempt` call is a **dry-run check** — it does not change your
account's username.

## 🚀 Installation

```bash
git clone https://github.com/chemix444/discord-username-scraper.git
cd discord-username-scraper
pip install -r requirements.txt
```

## ▶️ Usage

```bash
python main.py
```

The tool launches an **interactive menu**:

1. Generate + Check Random Usernames
2. Generate + Check using Wordlist
3. Generate + Check Patterned
4. Check from `usernames.txt` list
5. Check custom usernames (paste)
6. Settings / Config (including token setup)
7. View last stats
0. Exit

## 🖥️ Command-line (headless) usage

Pass any action flag and the tool runs once without prompts — ideal for cron,
CI, or scripting. With no arguments it falls back to the interactive menu.

```bash
# Generate and check 500 random usernames, 8 threads
python main.py --count 500 --strategy random --min-len 3 --max-len 6 --threads 8

# Check specific usernames
python main.py --check coolname anotherone third_name

# Check a file (one username per line) and export JSON
python main.py --input usernames.txt --export json

# Use a token from the CLI (implies --use-token) with low delays
python main.py --count 1000 --token "YOUR_TOKEN" --min-delay 0.1 --max-delay 0.3

# Fully non-interactive run using config defaults
python main.py --yes
```

Run `python main.py --help` for the full flag list.

## 🔑 Token Authentication (higher rate limits)

The public endpoint is rate limited **per IP** and throttles quickly. Supplying
a Discord user token switches checks to the authenticated endpoint, which is
limited **per account** and gives much more headroom. Rotating several tokens
spreads the load across accounts for even more.

Enable it by setting `use_token: true` in `config.yml`, then provide tokens by
**any** of these (they're all merged and de-duplicated):

1. **Environment variable** (safest place for secrets):
   ```bash
   export DISCORD_TOKEN="your_token_here"
   # or several, comma-separated:
   export DISCORD_TOKEN="token_one,token_two,token_three"
   ```
   A `.env` file with `DISCORD_TOKEN=...` is also picked up automatically.

2. **config.yml**:
   ```yaml
   use_token: true
   token: "your_token_here"
   ```

3. **tokens.txt** (one token per line) — best for rotating many tokens.
   Copy `tokens.txt.example` to `tokens.txt` and add your tokens.

You can also configure all of this interactively from **Settings → Configure
Discord token authentication** in the menu.

On startup each token is validated against `/users/@me`; invalid tokens are
dropped from rotation automatically. When a token is rate limited it's parked on
a short cooldown and a different token is used, so the run keeps moving.

> ⚠️ **A Discord token is a full account credential.** Anyone who has it can
> control the account. Never share, screenshot, or commit real tokens. Automating
> account actions can also violate Discord's Terms of Service — use at your own
> risk. `tokens.txt` and `.env` are already listed in `.gitignore`.

## ⚙️ Configuration (`config.yml`)

```yaml
threads: 5
min_delay: 0.8            # per-thread delay between requests (lower is safe with tokens)
max_delay: 1.5
default_min_length: 3
default_max_length: 6
default_count: 100

use_letters: true
use_digits: true
use_underscore: true
use_period: true

webhook_url: ""          # Add your Discord webhook here
use_proxies: false
resume_checks: true

# Token auth (higher rate limits)
use_token: false
token: ""                # or use tokens.txt / DISCORD_TOKEN env
tokens_path: "tokens.txt"
validate_tokens: true
```

## 📁 Output Files

All results are saved in the `results/` folder:

- `available_usernames.txt` — All available hits
- `known.txt` — All previously checked usernames (for resume)
- `stats.json` — Detailed session statistics
- `scrape_*.txt / .csv / .json` — Exported results

## ⚠️ Important Warnings

- Discord rate limits are aggressive; keep concurrency reasonable
- Without a token: **3–5 threads** and **≥ 0.7s delay** recommended
- With tokens you can raise threads and lower delays, but be considerate
- Use **residential proxies** for best success on the unauthenticated endpoint
- Respect Discord's Terms of Service

## 🧪 Development & Tests

The test suite is fully offline (all network calls are mocked, so nothing hits
Discord):

```bash
pip install -r requirements-dev.txt
pytest -q
```

CI runs the same tests on every push and pull request via GitHub Actions.

## 📜 License

This project is provided for **educational and research purposes only**.

---

**Made for username hunters** • Use responsibly.
