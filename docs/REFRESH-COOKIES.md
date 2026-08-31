# How to refresh Usage Loops cookies

The server3 collector is **dumb HTTP**. It reads saved session cookies (or
already-issued session tokens) and writes four public JSON files. It does
**not** log in, does **not** type passwords, and does **not** spend chat
tokens.

Sessions usually last **weeks**, not hours, and not a year. A password
change, “log out everywhere”, or a vendor forcing rotation kills them. A
datacenter IP (server3) may get blocked even when the cookie is still
valid — then re-export from a desktop browser, or use a token that is not
IP-pinned.

**Never paste cookie values into chat. Never commit them. Never put them
under `/var/www`.**

On server3 the live secrets directory is:

```
/opt/usage-loops/secrets/          # chmod 700 on the dir, 600 on files
                                   # owner: root or the cron user
```

A single `cookies.json` (or one file per provider) is enough. After a
copy:

```bash
chmod 600 /opt/usage-loops/secrets/*
```

When **one** card on https://monitor.profuctions.com/usage-loops/ goes
STALE, only that provider’s login expired. Re-export **that domain**, not
all four, unless you want a clean sweep.

---

## 1. Manual (human)

1. Sign into **grok.com**, **claude.ai**, **chatgpt.com**, and
   **cursor.com** in a desktop browser on the **same accounts**:
   `westvirginiadrones@gmail.com` / SuperGrok Heavy / Cursor Ultra.
   Use a real browser profile that is already logged in. If a site asks
   for a password or 2FA, complete that yourself — do not type secrets
   into an agent chat.

2. Export cookies **for those domains only**:
   - Cookie-Editor (Chrome/Firefox) → Export JSON, or
   - DevTools → Application → Cookies → the site’s host → copy names +
     values into a local JSON file.
   Netscape cookie-jar format is also fine.

   Useful names (not a complete list; export the whole domain):

   | Site | What the collector needs |
   |---|---|
   | claude.ai | `sessionKey`, `lastActiveOrg` (plus Cloudflare cookies if the server hits a challenge) |
   | chatgpt.com | `__Secure-next-auth.session-token` (or `.0` / `.1` shards) |
   | grok.com | `sso` / `sso-rw`, or a saved grok CLI bearer in the same file as `"token"` |
   | cursor.com | `WorkosCursorSessionToken` |

   Write the file **on the machine you exported from**, mode `600`. Do
   not paste the contents into Slack, email, or chat.

3. Copy it to server3 (not the web root):

   ```bash
   scp -P 22 ./cookies.json root@104.237.5.134:/opt/usage-loops/secrets/cookies.json
   ssh root@104.237.5.134 'chmod 600 /opt/usage-loops/secrets/cookies.json'
   ```

   Split files (`claude.json`, `chatgpt.json`, `grok.json`,
   `cursor.json`) work the same way. If you use a DO NOT DELETE key /
   `ACCESS.log` SSH key, append a one-line note there that you refreshed
   cookies — still never write the cookie values into that log.

4. Run the collector once by hand and confirm the public timestamps
   moved:

   ```bash
   ssh root@104.237.5.134 'python3 /opt/usage-loops/collect.py'
   curl -sS https://monitor.profuctions.com/usage-loops/usage-claude.json  | python3 -c "import sys,json; print(json.load(sys.stdin)['fetched_at'])"
   curl -sS https://monitor.profuctions.com/usage-loops/usage-chatgpt.json | python3 -c "import sys,json; print(json.load(sys.stdin)['fetched_at'])"
   curl -sS https://monitor.profuctions.com/usage-loops/usage-grok.json    | python3 -c "import sys,json; print(json.load(sys.stdin)['fetched_at'])"
   curl -sS https://monitor.profuctions.com/usage-loops/usage-cursor.json  | python3 -c "import sys,json; print(json.load(sys.stdin)['fetched_at'])"
   ```

   `fetched_at` should be “just now”. The page badges STALE if a file is
   older than ~45 minutes (cron is `*/15`).

5. If only one card is STALE, redo steps 1–4 for **that domain**.

### Shape of `cookies.json`

Cookie-Editor list, Netscape jar, or a domain map are all accepted:

```json
{
  "claude.ai": [
    {"name": "sessionKey", "value": "…", "domain": ".claude.ai"}
  ],
  "chatgpt.com": [
    {"name": "__Secure-next-auth.session-token", "value": "…", "domain": ".chatgpt.com"}
  ],
  "grok.com": [
    {"name": "sso", "value": "…", "domain": ".grok.com"}
  ],
  "cursor.com": [
    {"name": "WorkosCursorSessionToken", "value": "…", "domain": ".cursor.com"}
  ]
}
```

Optional saved tokens (still not chat API keys) can sit next to cookies:

```json
{
  "grok": { "token": "oidc-access-jwt-from-grok-login" },
  "chatgpt": { "access_token": "from-/api/auth/session" },
  "cursor": { "WorkosCursorSessionToken": "userId::jwt" }
}
```

---

## 2. AI prompt

Paste the block below into Cursor / Grok Bot / Claude **on a machine that
is already signed into grok.com, claude.ai, chatgpt.com, and cursor.com**.
If any site is logged out, stop and ask the human to sign in first.

````markdown
You are refreshing session cookies for the Usage Loops collector on server3.

Context
- Public board: https://monitor.profuctions.com/usage-loops/
- Server: server3 (104.237.5.134)
- Secrets dest: /opt/usage-loops/secrets/  (NOT /var/www)
- Collector: python3 /opt/usage-loops/collect.py  (or the copy in this repo: usage-loops/collect.py)
- Accounts already in the browser on THIS machine: westvirginiadrones@gmail.com / SuperGrok Heavy / Cursor Ultra
- Docs: docs/REFRESH-COOKIES.md

Hard rules
- NEVER print cookie or token values.
- NEVER put cookies in git.
- NEVER paste cookies into chat, Slack, or the PR.
- NEVER type a password, 2FA code, or recovery key. If a login/2FA/password is needed, STOP and ask the human to sign in on this machine.
- Do not use Playwright / a fresh Chromium profile if it is logged out while the user’s real Chrome (or Firefox) profile is logged in. Use the real signed-in browser profile.
- Do not call grok_usage.py hub-pulse. Do not spend chat tokens to “check usage”.
- chmod 600 on every secrets file. Owner root or the cron user.

Do this
1. Confirm the real browser profile is signed into grok.com, claude.ai, chatgpt.com, and cursor.com. If any is logged out, stop.
2. Export cookies (and any already-issued session tokens) for those four domains only. Cookie-Editor or DevTools Application → Cookies. Netscape jar or JSON.
3. Write them to a local file with mode 600, e.g. /tmp/usage-loops-cookies.json (permissions 600, not in the repo).
4. scp that file to server3:/opt/usage-loops/secrets/cookies.json (or split per provider). chmod 600 on the server. If you use a DO NOT DELETE / ACCESS.log SSH key, append one line to ACCESS.log that cookies were refreshed — still no secret values in the log.
5. SSH to server3 and run the collector once:
     python3 /opt/usage-loops/collect.py
   Log is /var/log/usage-loops.log (or the command’s stderr). Do not write logs into the web root.
6. Verify the public JSON timestamps moved (print only fetched_at / machine, never cookie headers):
     curl -sS https://monitor.profuctions.com/usage-loops/usage-claude.json
     curl -sS https://monitor.profuctions.com/usage-loops/usage-chatgpt.json
     curl -sS https://monitor.profuctions.com/usage-loops/usage-grok.json
     curl -sS https://monitor.profuctions.com/usage-loops/usage-cursor.json
7. If only one provider failed, re-export that domain only.
8. Delete the local temp cookie file when done.

Success looks like: four usage-*.json files with a fresh fetched_at and machine "server3 cron", and the public page no longer showing STALE on those cards.
````
