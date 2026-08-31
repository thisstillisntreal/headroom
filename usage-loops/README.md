# Usage Loops — server collector

This directory is a **cookie-based collector** for the public Usage Loops
board. A cron on **server3** reads saved session cookies and writes four
JSON files. It does **not** spend chat tokens. There is **no LLM** in the
loop. It does **not** replace Mac `headroom serve` / rotate-account.

Live board: https://monitor.profuctions.com/usage-loops/

| File | Provider | Clocks |
|---|---|---|
| `usage-claude.json` | Claude Max 5x | 5-hour session, weekly all-models, weekly Fable |
| `usage-chatgpt.json` | ChatGPT Plus | 5-hour + weekly (Codex/Work shared) |
| `usage-grok.json` | SuperGrok Heavy | weekly compute pool + Build/Imagine/Chat/Automations (not hub-pulse) |
| `usage-cursor.json` | Cursor Ultra | monthly Cursor Models / Other Models + **Grok Bot weekly** |

Grok Bot weekly comes from Cursor `get-sand-usage-status`, not grok.com.
SuperGrok is the grok.com Settings Usage / billing session — **not**
hub-pulse, **not** `grok_usage.py`.

If a provider fails, the previous JSON is left on disk. The page marks
the card **STALE** when `fetched_at` is older than ~45 minutes. The
collector never invents `used_percent`.

Refresh cookies: **[docs/REFRESH-COOKIES.md](../docs/REFRESH-COOKIES.md)**
(manual steps + a paste-ready AI prompt).

## Install on server3 (104.237.5.134)

stdlib Python 3.9+ only. No pip.

```bash
# code
sudo mkdir -p /opt/usage-loops /opt/usage-loops/secrets /var/log
sudo install -m 755 usage-loops/collect.py /opt/usage-loops/collect.py
sudo chmod 700 /opt/usage-loops/secrets

# public page (do not put secrets here)
sudo mkdir -p /var/www/monitor.profuctions.com/usage-loops
sudo install -m 644 usage-loops/index.html \
  /var/www/monitor.profuctions.com/usage-loops/index.html

# cron — logs to /var/log, not the web root
sudo install -m 644 usage-loops/crontab.example /etc/cron.d/usage-loops
```

Secrets live at `/opt/usage-loops/secrets/` (`chmod 600` on files). See
[REFRESH-COOKIES.md](../docs/REFRESH-COOKIES.md). Example layout (no real
values) is `secrets.example.json`.

Then run once:

```bash
sudo python3 /opt/usage-loops/collect.py
curl -sS https://monitor.profuctions.com/usage-loops/usage-claude.json | head
```

Cadence: **`*/15 * * * *`** on server3.

```bash
# dry-run prints cookie *names* only
python3 usage-loops/collect.py --secrets /opt/usage-loops/secrets --dry-run
```

## What this is not

- Not `headroom serve`, not account rotation, not the Mac menu bar.
- Not a Grok Bot routine and not an agent that “checks usage” by chatting.
- Not hub-pulse. Hub-pulse last-seen is a different clock and must not
  overwrite SuperGrok Heavy.
