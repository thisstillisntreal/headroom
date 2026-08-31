#!/usr/bin/env python3
"""Usage Loops collector — cookie/session HTTP, no AI credits, no LLM.

Read-only polls of each provider's own account-usage feed. Never sends a
chat/completion. Never invents used_percent: a failed provider leaves the
previous JSON on disk (the public page then ages into STALE).

This script is the server3 cron path. It does not touch `headroom serve`,
account rotation, or the Mac product.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

LOG = logging.getLogger("usage-loops")

DEFAULT_SECRETS = os.environ.get("USAGE_LOOPS_SECRETS", "/opt/usage-loops/secrets")
DEFAULT_OUT = os.environ.get(
    "USAGE_LOOPS_OUT", "/var/www/monitor.profuctions.com/usage-loops"
)
DEFAULT_MACHINE = os.environ.get("USAGE_LOOPS_MACHINE", "server3 cron")
REQUEST_TIMEOUT = int(os.environ.get("USAGE_LOOPS_TIMEOUT", "30"))
MAX_BODY = 1_000_000
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
PROVIDERS = ("claude", "chatgpt", "grok", "cursor")

# Known sticker prices. Used only when the provider named that exact plan and
# did not return a price. SuperGrok Heavy is omitted: Apple intro pricing
# is not the list price and must come from the billing session.
PLAN_COSTS = {
    ("claude", "Max 5x"): (100, 1200),
    ("chatgpt", "ChatGPT Plus"): (20, 240),
    ("cursor", "Ultra"): (200, 2400),
}

# Hosts we are allowed to send stored cookies to.
PROVIDER_HOSTS = {
    "claude": ("claude.ai", "www.claude.ai"),
    "chatgpt": ("chatgpt.com", "chat.openai.com", "auth.openai.com"),
    "grok": ("grok.com", "accounts.x.ai", "cli-chat-proxy.grok.com", "auth.x.ai"),
    "cursor": ("cursor.com", "www.cursor.com", "api2.cursor.sh", "cursor.sh"),
}

# Unified cookies.json keys that belong to one provider. Other providers'
# sections must not land in this store (a grok OIDC JWT must never become
# a Bearer on claude.ai / chatgpt.com / cursor.com).
PROVIDER_SECTIONS = {
    "claude": ("claude.ai", "www.claude.ai", "claude"),
    "chatgpt": ("chatgpt.com", "chat.openai.com", "chatgpt", "openai"),
    "grok": ("grok.com", "accounts.x.ai", "grok", "xai"),
    "cursor": ("cursor.com", "www.cursor.com", "api2.cursor.sh", "cursor"),
}

PROVIDER_DEFAULT_DOMAIN = {
    "claude": "claude.ai",
    "chatgpt": "chatgpt.com",
    "grok": "grok.com",
    "cursor": "cursor.com",
}

# Token slot names that may be sent as Authorization, and only to that
# provider's hosts.
PROVIDER_BEARER_KEYS = {
    "claude": (),
    "chatgpt": ("access_token", "chatgpt_access_token", "session_token"),
    "grok": ("token", "grok_token", "bearer"),
    "cursor": (),
}


class CollectError(Exception):
    """A provider read failed. Do not invent usage."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# ---------------------------------------------------------------------------
# numbers / time
# ---------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utcnow().isoformat(timespec="milliseconds")


def as_iso(value: Any) -> Optional[str]:
    """Normalize a provider timestamp to an ISO-8601 string, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        # ms vs seconds
        epoch = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit() or re.fullmatch(r"-?\d+\.\d+", text):
        try:
            return as_iso(float(text))
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def as_percent(value: Any) -> Optional[int]:
    """Copy a provider percent. Never invent. Reject out-of-range."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip().rstrip("%")
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if value < 0:
        return None
    if value > 100.5:
        return None
    return int(round(min(100.0, max(0.0, float(value)))))


def severity_of(percent: Optional[int], hinted: Any = None) -> str:
    hint = str(hinted or "").lower()
    if hint in ("normal", "warning", "critical"):
        return hint
    if percent is None:
        return "normal"
    if percent >= 85:
        return "critical"
    if percent >= 60:
        return "warning"
    return "normal"


def unwrap_val(value: Any) -> Any:
    if isinstance(value, dict) and "val" in value:
        return value["val"]
    return value


def first_present(mapping: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


# ---------------------------------------------------------------------------
# cookies / secrets — never log values
# ---------------------------------------------------------------------------

def _norm_domain(domain: str) -> str:
    return (domain or "").lower().lstrip(".")


def domain_matches(cookie_domain: str, host: str) -> bool:
    cookie = _norm_domain(cookie_domain)
    host = _norm_domain(host)
    if not cookie or not host:
        return not cookie
    return host == cookie or host.endswith("." + cookie)


class CookieStore:
    """In-memory cookie jar keyed by domain. Values are never printed."""

    def __init__(self) -> None:
        self._cookies: List[Tuple[str, str, str]] = []  # domain, name, value
        self.tokens: Dict[str, str] = {}
        self.meta: Dict[str, Any] = {}

    def add(self, name: str, value: str, domain: str = "") -> None:
        if not name or value is None:
            return
        self._cookies.append((_norm_domain(domain), name, str(value)))

    def set_token(self, name: str, value: str) -> None:
        if name and value:
            self.tokens[name] = str(value)

    def header_for(self, host: str) -> str:
        seen = {}
        for domain, name, value in self._cookies:
            if domain and not domain_matches(domain, host):
                continue
            seen[name] = value
        # Cookie-Editor sometimes splits next-auth session tokens.
        self._join_shards(seen, "__Secure-next-auth.session-token")
        self._join_shards(seen, "next-auth.session-token")
        return "; ".join(f"{k}={v}" for k, v in seen.items())

    @staticmethod
    def _join_shards(seen: Dict[str, str], base: str) -> None:
        if base in seen:
            return
        parts = []
        for idx in range(0, 8):
            key = f"{base}.{idx}"
            if key not in seen:
                break
            parts.append(seen[key])
        if parts:
            seen[base] = "".join(parts)

    def names_for(self, host: str) -> List[str]:
        header = self.header_for(host)
        if not header:
            return []
        return [part.split("=", 1)[0] for part in header.split("; ") if part]

    def get(self, name: str, host: Optional[str] = None) -> Optional[str]:
        for domain, cname, value in reversed(self._cookies):
            if cname != name:
                continue
            if host and domain and not domain_matches(domain, host):
                continue
            return value
        return None

    def has_any(self, hosts: Iterable[str]) -> bool:
        return any(self.header_for(host) for host in hosts) or bool(self.tokens)


def _looks_like_secret_key(key: str) -> bool:
    low = key.lower()
    return any(part in low for part in (
        "cookie", "token", "session", "secret", "password", "authorization",
        "bearer", "key", "sid", "jwt",
    ))


def ingest_mapping(store: CookieStore, mapping: Dict[str, Any],
                   default_domain: str = "") -> None:
    """Accept a dict of cookie-name → value, or structured secrets."""
    if not isinstance(mapping, dict):
        return
    cookies = mapping.get("cookies")
    if isinstance(cookies, list):
        ingest_cookie_list(store, cookies, default_domain)
    elif isinstance(cookies, dict):
        for name, value in cookies.items():
            if isinstance(value, str):
                store.add(name, value, default_domain)
    elif isinstance(cookies, str):
        ingest_cookie_header(store, cookies, default_domain)

    jar = mapping.get("cookie") or mapping.get("cookie_header")
    if isinstance(jar, str):
        ingest_cookie_header(store, jar, default_domain)

    for token_key in (
        "access_token", "token", "bearer", "session_token",
        "WorkosCursorSessionToken", "sessionKey", "grok_token",
        "chatgpt_access_token", "cursor_session",
    ):
        value = mapping.get(token_key)
        if isinstance(value, str) and value.strip():
            store.set_token(token_key, value.strip())

    for meta_key in ("org_id", "organization_id", "account_id", "email",
                     "lastActiveOrg"):
        if mapping.get(meta_key):
            store.meta[meta_key] = mapping[meta_key]

    # Flat cookie-name dict (Cookie-Editor "name: value" export, or
    # DevTools copy). Skip our own structural keys.
    skip = {
        "cookies", "cookie", "cookie_header", "access_token", "token",
        "bearer", "session_token", "grok_token", "chatgpt_access_token",
        "cursor_session", "org_id", "organization_id", "account_id",
        "email", "provider", "domain", "hosts", "note",
    }
    for name, value in mapping.items():
        if name in skip or not isinstance(value, str):
            continue
        if name in ("sessionKey", "WorkosCursorSessionToken",
                    "lastActiveOrg", "cf_clearance", "__cf_bm",
                    "sso", "sso-rw", "ssoSession"):
            store.add(name, value, default_domain)
        elif name.startswith("__Secure-") or name.startswith("__Host-"):
            store.add(name, value, default_domain)
        elif _looks_like_secret_key(name) and len(value) > 8:
            store.add(name, value, default_domain)


def ingest_cookie_header(store: CookieStore, header: str,
                         domain: str = "") -> None:
    for part in header.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        store.add(name.strip(), value, domain)


def ingest_cookie_list(store: CookieStore, items: List[Any],
                       default_domain: str = "") -> None:
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("key")
        value = item.get("value")
        domain = item.get("domain") or default_domain
        if name and value is not None:
            store.add(str(name), str(value), str(domain or ""))


def ingest_netscape(store: CookieStore, text: str) -> None:
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            parts = re.split(r"\s+", line)
        if len(parts) < 7:
            continue
        domain, _flag, _path, _secure, _expiry, name, value = parts[:7]
        store.add(name, value, domain)


KNOWN_HOST_KEYS = {
    "claude.ai": "claude.ai", "www.claude.ai": "claude.ai",
    "chatgpt.com": "chatgpt.com", "chat.openai.com": "chatgpt.com",
    "grok.com": "grok.com", "accounts.x.ai": "grok.com",
    "cursor.com": "cursor.com", "www.cursor.com": "cursor.com",
    "api2.cursor.sh": "cursor.com",
    "claude": "claude.ai", "chatgpt": "chatgpt.com",
    "openai": "chatgpt.com", "grok": "grok.com", "xai": "grok.com",
    "cursor": "cursor.com",
}


def ingest_blob(store: CookieStore, blob: Any, default_domain: str = "",
                provider: Optional[str] = None) -> None:
    if isinstance(blob, list):
        ingest_cookie_list(store, blob, default_domain)
        return
    if isinstance(blob, str):
        text = blob.strip()
        if text.lower().startswith("# netscape") or "\tTRUE\t" in text:
            ingest_netscape(store, text)
        elif "=" in text and "\n" not in text:
            ingest_cookie_header(store, text, default_domain)
        else:
            ingest_netscape(store, text)
        return
    if not isinstance(blob, dict):
        return
    # Unified file: {"claude.ai": [...], "chatgpt.com": {...}, "claude": {...}}
    # When `provider` is set, only that provider's sections are ingested.
    allowed = set(PROVIDER_SECTIONS[provider]) if provider else None
    matched = False
    for key, domain in KNOWN_HOST_KEYS.items():
        if key not in blob:
            continue
        if allowed is not None and key not in allowed:
            continue
        ingest_blob(store, blob[key], domain, provider=provider)
        matched = True
    if matched:
        if provider:
            ingest_mapping_scoped(store, blob, provider, default_domain)
        else:
            ingest_mapping(store, blob, default_domain)
        return
    ingest_mapping(store, blob, default_domain)


def ingest_mapping_scoped(store: CookieStore, mapping: Dict[str, Any],
                          provider: str, default_domain: str) -> None:
    """Top-level tokens from a unified file: only this provider's slots."""
    if not isinstance(mapping, dict):
        return
    for token_key in PROVIDER_BEARER_KEYS.get(provider, ()):
        value = mapping.get(token_key)
        if isinstance(value, str) and value.strip():
            store.set_token(token_key, value.strip())
    if provider == "cursor":
        value = mapping.get("WorkosCursorSessionToken")
        if isinstance(value, str) and value.strip():
            store.set_token("WorkosCursorSessionToken", value.strip())
            store.add("WorkosCursorSessionToken", value.strip(), default_domain)
    if provider == "claude":
        org = mapping.get("org_id") or mapping.get("organization_id") or mapping.get("lastActiveOrg")
        if org:
            store.meta["org_id"] = org


def load_secrets(secrets_dir: str) -> Dict[str, CookieStore]:
    stores = {name: CookieStore() for name in PROVIDERS}
    if not os.path.isdir(secrets_dir):
        raise CollectError(f"secrets directory missing: {secrets_dir}")
    try:
        mode = os.stat(secrets_dir).st_mode & 0o777
    except OSError as error:
        raise CollectError(f"cannot stat secrets dir: {error}") from error
    if mode & 0o077:
        LOG.warning("secrets dir mode is %03o (want 700 or 600 files)", mode)

    names = sorted(os.listdir(secrets_dir))
    for name in names:
        if name.startswith(".") or name.endswith(".md") or name.endswith(".example"):
            continue
        path = os.path.join(secrets_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except OSError as error:
            LOG.warning("skip unreadable %s", name)
            continue
        low = name.lower()
        target = None
        for provider in PROVIDERS:
            if provider in low:
                target = provider
                break
        try:
            blob: Any
            if raw.lstrip().startswith(("{", "[")):
                blob = json.loads(raw)
            else:
                blob = raw
        except json.JSONDecodeError:
            blob = raw
        if target:
            ingest_blob(
                stores[target], blob,
                PROVIDER_DEFAULT_DOMAIN[target],
                provider=target,
            )
        else:
            # cookies.json / tokens.json — each provider gets only its section
            for provider in PROVIDERS:
                ingest_blob(
                    stores[provider], blob,
                    PROVIDER_DEFAULT_DOMAIN[provider],
                    provider=provider,
                )
    return stores


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def bearer_for_host(store: CookieStore, host: str) -> Optional[str]:
    """Authorization only for the host family that owns the token slot."""
    host = (host or "").lower()
    if host.endswith("chatgpt.com") or host.endswith("openai.com"):
        for key in PROVIDER_BEARER_KEYS["chatgpt"]:
            value = store.tokens.get(key)
            if value:
                return value
        return None
    if (
        host.endswith("grok.com")
        or host.endswith("x.ai")
        or "grok" in host
    ):
        for key in PROVIDER_BEARER_KEYS["grok"]:
            value = store.tokens.get(key)
            if value:
                return value
        return None
    return None


def http_json(
    url: str,
    store: CookieStore,
    *,
    method: str = "GET",
    body: Optional[bytes] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    origin: Optional[str] = None,
) -> Any:
    host = urllib.request.urlparse(url).hostname or ""
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    cookie = store.header_for(host)
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = origin
        headers["Referer"] = origin.rstrip("/") + "/"
    token = bearer_for_host(store, host)
    if token and "Authorization" not in (extra_headers or {}):
        headers["Authorization"] = "Bearer " + token
    if extra_headers:
        headers.update(extra_headers)
    if body is not None and "Content-Type" not in headers:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        response = opener.open(request, timeout=REQUEST_TIMEOUT)
    except urllib.error.HTTPError as error:
        try:
            error.read(200)
        except OSError:
            pass
        raise CollectError(
            f"{method} {url} -> HTTP {error.code}"
        ) from error
    except urllib.error.URLError as error:
        raise CollectError(f"{method} {url} failed: {error.reason}") from error
    with response:
        raw = response.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise CollectError(f"{url} response too large")
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise CollectError(f"{url} empty body")
    if text[0] not in "{[":
        raise CollectError(f"{url} not JSON (login wall or Cloudflare?)")
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise CollectError(f"{url} invalid JSON") from error


# ---------------------------------------------------------------------------
# snapshot shape
# ---------------------------------------------------------------------------

def limit_row(
    *,
    id: str,
    label: str,
    clock: str,
    used_percent: Optional[int],
    resets_at: Any = None,
    severity: Any = None,
    active_now: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    if used_percent is None:
        return None
    row = {
        "id": id,
        "label": label,
        "clock": clock,
        "used_percent": used_percent,
        "resets_at": as_iso(resets_at),
        "severity": severity_of(used_percent, severity),
        "active_now": bool(used_percent > 0 if active_now is None else active_now),
    }
    return row


def snapshot(
    provider: str,
    plan: str,
    limits: List[Dict[str, Any]],
    *,
    subscription: Optional[Dict[str, Any]] = None,
    note: str = "",
    machine: str = DEFAULT_MACHINE,
) -> Dict[str, Any]:
    if not limits:
        raise CollectError(f"{provider}: no usable limits (refusing to invent)")
    sub = dict(subscription or {})
    if "plan_name" not in sub:
        sub["plan_name"] = plan
    costs = PLAN_COSTS.get((provider, plan))
    if costs and "cost_monthly_usd" not in sub:
        sub["cost_monthly_usd"], sub["cost_yearly_usd"] = costs
    return {
        "provider": provider,
        "plan": plan,
        "machine": machine,
        "fetched_at": iso_now(),
        "subscription": sub,
        "limits": limits,
        "note": note,
    }


def atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".usage-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Claude — claude.ai org usage API
# ---------------------------------------------------------------------------

def parse_claude_usage(payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(payload, dict):
        raise CollectError("claude usage: unexpected payload")
    rows: List[Dict[str, Any]] = []
    limits = payload.get("limits")
    if isinstance(limits, list) and limits:
        session = weekly = fable = None
        for item in limits:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind") or item.get("type")
            pct = as_percent(first_present(
                item, "utilization", "used_percent", "percent", "usage_percent"
            ))
            resets = first_present(item, "resets_at", "resetsAt")
            active = item.get("is_active")
            if isinstance(active, bool):
                pass
            else:
                active = None
            if kind in ("session", "five_hour", "5h"):
                session = limit_row(
                    id="session",
                    label="Session (5-hour window)",
                    clock="5-hour",
                    used_percent=pct,
                    resets_at=resets,
                    severity=item.get("severity"),
                    active_now=active,
                )
            elif kind in ("weekly_all", "seven_day", "7d", "weekly"):
                weekly = limit_row(
                    id="weekly_all",
                    label="Weekly — all models",
                    clock="weekly",
                    used_percent=pct,
                    resets_at=resets,
                    severity=item.get("severity"),
                    active_now=active,
                )
            elif kind in ("weekly_scoped", "seven_day_scoped"):
                name = (
                    (((item.get("scope") or {}).get("model") or {})
                     .get("display_name"))
                    or item.get("display_name")
                    or ""
                )
                if re.search(r"fable", str(name), re.I):
                    fable = limit_row(
                        id="weekly_fable",
                        label="Weekly — Fable",
                        clock="weekly",
                        used_percent=pct,
                        resets_at=resets,
                        severity=item.get("severity"),
                        active_now=active,
                    )
        for row in (session, weekly, fable):
            if row:
                rows.append(row)
    # Older five_hour / seven_day object shape
    if not rows:
        five = payload.get("five_hour") or payload.get("fiveHour")
        seven = payload.get("seven_day") or payload.get("sevenDay")
        if isinstance(five, dict):
            row = limit_row(
                id="session",
                label="Session (5-hour window)",
                clock="5-hour",
                used_percent=as_percent(five.get("utilization")),
                resets_at=five.get("resets_at") or five.get("resetsAt"),
            )
            if row:
                rows.append(row)
        if isinstance(seven, dict):
            row = limit_row(
                id="weekly_all",
                label="Weekly — all models",
                clock="weekly",
                used_percent=as_percent(seven.get("utilization")),
                resets_at=seven.get("resets_at") or seven.get("resetsAt"),
            )
            if row:
                rows.append(row)
        for key, label_id, label in (
            ("seven_day_fable", "weekly_fable", "Weekly — Fable"),
            ("seven_day_omelette", "weekly_fable", "Weekly — Fable"),
        ):
            block = payload.get(key)
            if isinstance(block, dict):
                row = limit_row(
                    id=label_id,
                    label=label,
                    clock="weekly",
                    used_percent=as_percent(block.get("utilization")),
                    resets_at=block.get("resets_at") or block.get("resetsAt"),
                )
                if row:
                    rows.append(row)
    if not rows:
        raise CollectError("claude usage: no usable percent fields")
    return rows


def parse_claude_subscription(payload: Any) -> Dict[str, Any]:
    sub: Dict[str, Any] = {}
    if not isinstance(payload, dict):
        return sub
    inner = payload.get("subscription") if isinstance(payload.get("subscription"), dict) else payload
    plan = (
        inner.get("plan_name") or inner.get("planName")
        or inner.get("display_name") or inner.get("tier")
        or payload.get("plan")
    )
    if isinstance(plan, str) and plan:
        # Normalize common Anthropic labels
        if re.search(r"max\s*5", plan, re.I):
            plan = "Max 5x"
        sub["plan_name"] = plan
    status = inner.get("status") or inner.get("subscription_status")
    if status:
        sub["status"] = str(status).lower()
    for src, dest in (
        ("next_renewal_at", "next_renewal_at"),
        ("current_period_end", "next_renewal_at"),
        ("renews_at", "next_renewal_at"),
        ("subscribed_at", "subscribed_at"),
        ("created_at", "subscribed_at"),
        ("member_since", "member_since"),
        ("email", "email"),
    ):
        iso = as_iso(inner.get(src)) if src != "email" else inner.get(src)
        if src == "email" and isinstance(iso, str):
            sub["email"] = iso
        elif src != "email" and iso and dest not in sub:
            sub[dest] = iso
    return sub


def collect_claude(store: CookieStore, machine: str) -> Dict[str, Any]:
    if not store.has_any(PROVIDER_HOSTS["claude"]):
        raise CollectError("claude: no cookies/tokens in secrets")
    org = (
        store.meta.get("org_id")
        or store.meta.get("organization_id")
        or store.meta.get("lastActiveOrg")
        or store.get("lastActiveOrg", "claude.ai")
    )
    if not org:
        orgs = http_json(
            "https://claude.ai/api/organizations",
            store,
            origin="https://claude.ai",
        )
        org = _pick_claude_org(orgs)
    if not org:
        raise CollectError("claude: no organization id")
    usage = http_json(
        f"https://claude.ai/api/organizations/{org}/usage",
        store,
        origin="https://claude.ai",
    )
    limits = parse_claude_usage(usage)
    sub: Dict[str, Any] = {}
    for path in (
        f"https://claude.ai/api/organizations/{org}/subscription_details",
        f"https://claude.ai/api/organizations/{org}",
        "https://claude.ai/api/account",
    ):
        try:
            extra = http_json(path, store, origin="https://claude.ai")
            parsed = parse_claude_subscription(extra)
            for key, value in parsed.items():
                sub.setdefault(key, value)
        except CollectError:
            continue
    plan = sub.get("plan_name") or "Max 5x"
    return snapshot(
        "claude", plan, limits,
        subscription=sub,
        machine=machine,
        note=(
            "Live from claude.ai /api/organizations/{org}/usage "
            "(server3 cron, session cookies). No chat tokens spent."
        ),
    )


def _pick_claude_org(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        for key in ("uuid", "id", "organization_uuid"):
            if payload.get(key):
                return str(payload[key])
        items = payload.get("organizations") or payload.get("data") or []
    elif isinstance(payload, list):
        items = payload
    else:
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("uuid"):
            return str(item["uuid"])
        if item.get("id"):
            return str(item["id"])
    return None


# ---------------------------------------------------------------------------
# ChatGPT Plus — wham/usage + codex/usage
# ---------------------------------------------------------------------------

def _chatgpt_window(block: Any) -> Tuple[Optional[int], Any, Optional[int]]:
    if not isinstance(block, dict):
        return None, None, None
    pct = as_percent(first_present(
        block, "used_percent", "usedPercent", "utilization"
    ))
    resets = first_present(
        block, "resets_at", "resetsAt", "reset_at", "resetAt"
    )
    seconds = first_present(
        block, "limit_window_seconds", "limitWindowSeconds", "window_seconds"
    )
    after = first_present(
        block, "reset_after_seconds", "resetAfterSeconds"
    )
    if resets is None and isinstance(after, (int, float)):
        resets = utcnow() + timedelta(seconds=float(after))
    window = None
    if isinstance(seconds, (int, float)) and seconds > 0:
        window = int(seconds)
    return pct, resets, window


def parse_chatgpt_usage(payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(payload, dict):
        raise CollectError("chatgpt usage: unexpected payload")
    rate = payload.get("rate_limit") or payload.get("rateLimit") or payload
    if not isinstance(rate, dict):
        raise CollectError("chatgpt usage: no rate_limit")
    primary = (
        rate.get("primary_window") or rate.get("primaryWindow")
        or payload.get("five_hour") or payload.get("fiveHour")
    )
    secondary = (
        rate.get("secondary_window") or rate.get("secondaryWindow")
        or payload.get("weekly")
    )
    p_pct, p_reset, _p_win = _chatgpt_window(primary)
    s_pct, s_reset, _s_win = _chatgpt_window(secondary)
    rows: List[Dict[str, Any]] = []
    # Prefer the window length the API reported when labelling.
    if p_pct is not None:
        rows.append(limit_row(
            id="5h",
            label="5-hour (Codex/Work shared)",
            clock="5-hour",
            used_percent=p_pct,
            resets_at=p_reset,
        ))
    if s_pct is not None:
        rows.append(limit_row(
            id="weekly",
            label="Weekly (Codex/Work shared)",
            clock="weekly",
            used_percent=s_pct,
            resets_at=s_reset,
        ))
    rows = [row for row in rows if row]
    if not rows:
        raise CollectError("chatgpt usage: no usable percent fields")
    return rows


def merge_chatgpt_limits(wham: List[Dict[str, Any]],
                         codex: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Both endpoints report the same shared bars. Prefer a reading that
    actually carries used_percent; do not invent a blend."""
    by_id = {row["id"]: row for row in wham}
    for row in codex:
        if row["id"] not in by_id:
            by_id[row["id"]] = row
    order = ["5h", "weekly"]
    return [by_id[key] for key in order if key in by_id]


def parse_chatgpt_subscription(payload: Any) -> Dict[str, Any]:
    sub: Dict[str, Any] = {}
    if not isinstance(payload, dict):
        return sub
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    plan = (
        payload.get("plan_type") or payload.get("planType")
        or payload.get("plan") or user.get("plan_type")
    )
    if isinstance(plan, str):
        if plan.lower() in ("plus", "chatgpt_plus", "chatgpt plus"):
            plan = "ChatGPT Plus"
        sub["plan_name"] = plan
    email = user.get("email") or payload.get("email")
    if email:
        sub["email"] = email
    token = payload.get("accessToken") or payload.get("access_token")
    account = (
        payload.get("account") if isinstance(payload.get("account"), dict) else {}
    )
    account_id = (
        payload.get("account_id") or payload.get("accountId")
        or account.get("id")
    )
    renew = first_present(
        payload, "expires_at", "expiresAt", "active_until",
        "chatgpt_subscription_active_until",
    )
    if renew:
        iso = as_iso(renew)
        if iso:
            sub["next_renewal_at"] = iso
    if token:
        sub["_access_token"] = token  # stripped before write
    if account_id:
        sub["_account_id"] = str(account_id)
    if not sub.get("status"):
        sub["status"] = "active"
    return sub


def collect_chatgpt(store: CookieStore, machine: str) -> Dict[str, Any]:
    if not store.has_any(PROVIDER_HOSTS["chatgpt"]) and "access_token" not in store.tokens:
        raise CollectError("chatgpt: no cookies/tokens in secrets")
    session_sub: Dict[str, Any] = {}
    try:
        session = http_json(
            "https://chatgpt.com/api/auth/session",
            store,
            origin="https://chatgpt.com",
        )
        session_sub = parse_chatgpt_subscription(session)
        token = session_sub.pop("_access_token", None)
        account_id = session_sub.pop("_account_id", None)
        if token:
            store.set_token("access_token", token)
        if account_id:
            store.meta["account_id"] = account_id
    except CollectError as error:
        LOG.info("chatgpt session endpoint skipped: %s", error)
        session_sub.pop("_access_token", None)
        session_sub.pop("_account_id", None)

    extra = {}
    account_id = store.meta.get("account_id")
    if account_id:
        extra["ChatGPT-Account-Id"] = str(account_id)

    errors = []
    wham_rows: List[Dict[str, Any]] = []
    codex_rows: List[Dict[str, Any]] = []
    for label, url in (
        ("wham", "https://chatgpt.com/backend-api/wham/usage"),
        ("codex", "https://chatgpt.com/backend-api/codex/usage"),
    ):
        try:
            payload = http_json(
                url, store, origin="https://chatgpt.com", extra_headers=extra or None,
            )
            rows = parse_chatgpt_usage(payload)
            if label == "wham":
                wham_rows = rows
            else:
                codex_rows = rows
        except CollectError as error:
            errors.append(str(error))
    limits = merge_chatgpt_limits(wham_rows, codex_rows)
    if not limits:
        raise CollectError("chatgpt: " + "; ".join(errors) if errors else "no usage")
    plan = session_sub.get("plan_name") or "ChatGPT Plus"
    session_sub.setdefault("plan_name", plan)
    session_sub.setdefault("status", "active")
    return snapshot(
        "chatgpt", plan, limits,
        subscription=session_sub,
        machine=machine,
        note=(
            "Live from chatgpt.com/backend-api/wham/usage and "
            "/backend-api/codex/usage (same shared 5h + weekly bars). "
            "No chat tokens spent."
        ),
    )


# ---------------------------------------------------------------------------
# SuperGrok Heavy — grok.com Settings Usage / billing session
# ---------------------------------------------------------------------------

GROK_PRODUCTS = (
    (("build", "grokbuild", "product_grok_build", "app builder"),
     "build", "App Builder (share of week)"),
    (("imagine", "grokimagine", "product_grok_imagine"),
     "imagine", "Imagine (share of week)"),
    (("chat", "grokchat", "product_grok_chat"),
     "chat", "Chat (share of week)"),
    (("automation", "grokautomation", "product_grok_automation"),
     "automations", "Automations (share of week)"),
)


def _grok_product_match(name: str) -> Optional[Tuple[str, str]]:
    compact = re.sub(r"[^a-z]", "", name.lower())
    for needles, pid, label in GROK_PRODUCTS:
        if any(n.replace("_", "") in compact or compact in n.replace("_", "")
               for n in needles):
            return pid, label
    return None


def parse_grok_credits(payload: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Weekly SuperGrok pool + product split. Refuse monthly-only CLI billing
    that lacks creditUsagePercent — that is not the Settings Usage clock,
    and we will not invent a weekly percent from monthly units."""
    if not isinstance(payload, dict):
        raise CollectError("grok: unexpected payload")
    config = payload.get("config") if isinstance(payload.get("config"), dict) else payload
    if not isinstance(config, dict):
        raise CollectError("grok: no config")

    # Reject the hub-pulse / monthly-units shape when weekly credits are absent.
    weekly_pct = as_percent(first_present(
        config, "creditUsagePercent", "credit_usage_percent"
    ))
    period = config.get("currentPeriod") or config.get("current_period") or {}
    period_type = ""
    period_end = None
    if isinstance(period, dict):
        period_type = str(period.get("type") or period.get("period_type") or "")
        period_end = period.get("end")
    # Weekly reset is currentPeriod.end ONLY. billingPeriodEnd is the Apple
    # / subscription renew (a different clock). Never promote it to weekly.

    if weekly_pct is None:
        raise CollectError(
            "grok: no creditUsagePercent (refusing monthly-units / hub-pulse fallback)"
        )

    clock = "weekly"
    if "MONTH" in period_type.upper():
        # Still a real provider percent, but badge the clock the API named.
        clock = "monthly"

    rows: List[Dict[str, Any]] = []
    weekly = limit_row(
        id="weekly",
        label="Weekly SuperGrok Heavy" if clock == "weekly" else "SuperGrok Heavy",
        clock=clock,
        used_percent=weekly_pct,
        resets_at=period_end,
        active_now=weekly_pct > 0,
    )
    if weekly:
        rows.append(weekly)

    products = config.get("productUsage") or config.get("product_usage") or []
    if isinstance(products, list):
        for item in products:
            if not isinstance(item, dict):
                continue
            name = str(item.get("product") or item.get("name") or "")
            matched = _grok_product_match(name)
            if not matched:
                continue
            pid, label = matched
            pct = as_percent(first_present(
                item, "usagePercent", "usage_percent", "used_percent"
            ))
            row = limit_row(
                id=pid,
                label=label,
                clock="weekly",
                used_percent=pct,
                resets_at=None,
                active_now=bool(pct and pct > 0),
            )
            if row:
                rows.append(row)

    sub: Dict[str, Any] = {
        "plan_name": "SuperGrok Heavy",
        "status": "active",
        "source": "grok.com usage / billing session",
    }
    # Subscription renew is not the weekly reset.
    renew = as_iso(first_present(
        config,
        "subscriptionEnd", "subscription_end",
        "billingPeriodEnd", "billing_period_end",
    ))
    if renew:
        sub["next_renewal_at"] = renew
    return rows, sub


def collect_grok(store: CookieStore, machine: str) -> Dict[str, Any]:
    if not store.has_any(PROVIDER_HOSTS["grok"]):
        raise CollectError("grok: no cookies/tokens in secrets")
    extra = {
        "x-xai-token-auth": "xai-grok-cli",
        "x-grok-client-surface": "grok-web",
    }
    errors = []
    payload = None
    for url, headers, origin in (
        (
            "https://cli-chat-proxy.grok.com/v1/billing?format=credits",
            extra,
            "https://grok.com",
        ),
        (
            "https://grok.com/rest/billing?format=credits",
            None,
            "https://grok.com",
        ),
    ):
        try:
            payload = http_json(
                url, store, extra_headers=headers, origin=origin,
            )
            break
        except CollectError as error:
            errors.append(str(error))
    if payload is None:
        raise CollectError("grok: " + "; ".join(errors))
    limits, sub = parse_grok_credits(payload)
    # Prefer a subscription renew from a non-credits billing call only when
    # the payload itself includes one that is not the weekly window.
    cfg = payload.get("config") if isinstance(payload.get("config"), dict) else payload
    apple_end = as_iso(first_present(
        cfg if isinstance(cfg, dict) else {},
        "subscriptionEnd", "subscription_end",
    ))
    if apple_end:
        sub["next_renewal_at"] = apple_end
    return snapshot(
        "grok", "SuperGrok Heavy", limits,
        subscription=sub,
        machine=machine,
        note=(
            "Live from grok.com Settings Usage / billing session "
            "(weekly compute pool + product split). "
            "Not hub-pulse. Not grok.com chat. Grok Bot weekly is on the Cursor card."
        ),
    )


# ---------------------------------------------------------------------------
# Cursor Ultra — dashboard spending + Grok Bot weekly
# ---------------------------------------------------------------------------

def parse_cursor_plan_info(payload: Any) -> Dict[str, Any]:
    sub: Dict[str, Any] = {}
    if not isinstance(payload, dict):
        return sub
    info = payload.get("planInfo") or payload.get("plan_info") or payload
    if not isinstance(info, dict):
        return sub
    name = info.get("planName") or info.get("plan_name") or info.get("membershipType")
    if isinstance(name, str) and name:
        if name.lower() == "ultra":
            name = "Ultra"
        sub["plan_name"] = name
    price = info.get("price") or info.get("displayPrice")
    if isinstance(price, str):
        match = re.search(r"(\d+(?:\.\d+)?)", price)
        if match and "cost_monthly_usd" not in sub:
            monthly = float(match.group(1))
            sub["cost_monthly_usd"] = int(monthly) if monthly.is_integer() else monthly
            sub["cost_yearly_usd"] = int(sub["cost_monthly_usd"] * 12)
    end = first_present(
        info, "billingCycleEnd", "billing_cycle_end", "next_renewal_at"
    )
    iso = as_iso(end)
    if iso:
        sub["next_renewal_at"] = iso
    start = first_present(info, "subscribedAt", "subscribed_at")
    iso_s = as_iso(start)
    if iso_s:
        sub["subscribed_at"] = iso_s
    email = info.get("email") or payload.get("email")
    if email:
        sub["email"] = email
    sub.setdefault("status", "active")
    return sub


def parse_cursor_period_usage(payload: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if not isinstance(payload, dict):
        raise CollectError("cursor period: unexpected payload")
    plan = (
        payload.get("planUsage") or payload.get("plan_usage")
        or (payload.get("individualUsage") or {}).get("plan")
        or payload
    )
    if not isinstance(plan, dict):
        raise CollectError("cursor period: no planUsage")
    auto = as_percent(first_present(
        plan, "autoPercentUsed", "auto_percent_used"
    ))
    other = as_percent(first_present(
        plan, "apiPercentUsed", "api_percent_used"
    ))
    reset = first_present(
        payload, "billingCycleEnd", "billing_cycle_end"
    ) or first_present(plan, "billingCycleEnd", "billing_cycle_end")
    rows: List[Dict[str, Any]] = []
    cursor_models = limit_row(
        id="cursor_models",
        label="Cursor Models (Grok + Composer)",
        clock="monthly",
        used_percent=auto,
        resets_at=reset,
        active_now=True if auto is not None else None,
    )
    other_models = limit_row(
        id="other_models",
        label="Other Models",
        clock="monthly",
        used_percent=other,
        resets_at=reset,
        active_now=True if other is not None else None,
    )
    if cursor_models:
        rows.append(cursor_models)
    if other_models:
        rows.append(other_models)
    if not rows:
        raise CollectError("cursor period: no usable percent fields")
    extra = {}
    iso = as_iso(reset)
    if iso:
        extra["next_renewal_at"] = iso
    return rows, extra


def parse_cursor_sand(payload: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    inner = payload.get("usage") if isinstance(payload.get("usage"), dict) else payload
    if inner.get("hasNonZeroIncludedLimit") is False:
        return None
    pct = as_percent(first_present(
        inner, "usagePercent", "usage_percent", "usedPercent", "used_percent"
    ))
    if pct is None:
        return None
    resets = first_present(inner, "resetsAt", "resets_at", "resetAt")
    return limit_row(
        id="grok_bot_weekly",
        label="Grok Bot (weekly)",
        clock="weekly",
        used_percent=pct,
        resets_at=resets,
        active_now=True,
    )


def collect_cursor(store: CookieStore, machine: str) -> Dict[str, Any]:
    session = (
        store.tokens.get("WorkosCursorSessionToken")
        or store.tokens.get("session_token")
        or store.tokens.get("cursor_session")
        or store.get("WorkosCursorSessionToken", "cursor.com")
    )
    if session and not store.get("WorkosCursorSessionToken", "cursor.com"):
        store.add("WorkosCursorSessionToken", session, "cursor.com")
    if not store.has_any(PROVIDER_HOSTS["cursor"]):
        raise CollectError("cursor: no cookies/tokens in secrets")

    empty = b"{}"
    origin = "https://cursor.com"
    extras = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
    }
    plan_sub: Dict[str, Any] = {}
    for url in (
        "https://cursor.com/api/dashboard/get-plan-info",
        "https://api2.cursor.sh/aiserver.v1.DashboardService/GetPlanInfo",
    ):
        try:
            plan_sub = parse_cursor_plan_info(http_json(
                url, store, method="POST", body=empty,
                extra_headers=extras, origin=origin,
            ))
            if plan_sub:
                break
        except CollectError as error:
            LOG.info("cursor plan-info skipped: %s", error)

    period_rows: List[Dict[str, Any]] = []
    period_extra: Dict[str, Any] = {}
    errors = []
    for url in (
        "https://cursor.com/api/dashboard/get-current-period-usage",
        "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage",
    ):
        try:
            period_rows, period_extra = parse_cursor_period_usage(http_json(
                url, store, method="POST", body=empty,
                extra_headers=extras, origin=origin,
            ))
            break
        except CollectError as error:
            errors.append(str(error))
    if not period_rows:
        raise CollectError("cursor: " + "; ".join(errors) if errors else "no period usage")

    # Grok Bot weekly is required on this card. HTTP failure or a missing
    # percent is fail-closed (keep the previous JSON). An explicit
    # hasNonZeroIncludedLimit=false is a successful "no Grok Bot pool".
    sand_row = None
    sand_absent = False
    sand_errors = []
    for url in (
        "https://cursor.com/api/dashboard/get-sand-usage-status",
        "https://api2.cursor.sh/aiserver.v1.DashboardService/GetSandUsageStatus",
    ):
        try:
            payload = http_json(
                url, store, method="POST", body=empty,
                extra_headers=extras, origin=origin,
            )
            inner = (
                payload.get("usage")
                if isinstance(payload, dict) and isinstance(payload.get("usage"), dict)
                else payload
            )
            if isinstance(inner, dict) and inner.get("hasNonZeroIncludedLimit") is False:
                sand_absent = True
                sand_row = None
                break
            sand_row = parse_cursor_sand(payload)
            if sand_row:
                break
            sand_errors.append("get-sand-usage-status: no usable percent")
        except CollectError as error:
            sand_errors.append(str(error))
    if not sand_absent and sand_row is None:
        raise CollectError(
            "cursor: Grok Bot weekly required — "
            + ("; ".join(sand_errors) if sand_errors else "get-sand-usage-status failed")
        )
    limits = list(period_rows)
    if sand_row:
        limits.append(sand_row)

    sub = {"plan_name": "Ultra", "status": "active"}
    sub.update(plan_sub)
    for key, value in period_extra.items():
        sub.setdefault(key, value)
    plan = sub.get("plan_name") or "Ultra"
    return snapshot(
        "cursor", plan, limits,
        subscription=sub,
        machine=machine,
        note=(
            "Live from cursor.com dashboard spending: get-plan-info, "
            "get-current-period-usage, get-sand-usage-status. "
            "Grok Bot weekly is this card, not grok.com."
        ),
    )


COLLECTORS = {
    "claude": collect_claude,
    "chatgpt": collect_chatgpt,
    "grok": collect_grok,
    "cursor": collect_cursor,
}


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def out_path(out_dir: str, provider: str) -> str:
    return os.path.join(out_dir, f"usage-{provider}.json")


def run_one(provider: str, store: CookieStore, out_dir: str,
            machine: str) -> str:
    payload = COLLECTORS[provider](store, machine)
    atomic_write_json(out_path(out_dir, provider), payload)
    return payload["fetched_at"]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Usage Loops cookie collector (no AI credits)."
    )
    parser.add_argument("--secrets", default=DEFAULT_SECRETS,
                        help="directory of cookie/token files (chmod 600)")
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help="directory for usage-*.json (web root)")
    parser.add_argument("--machine", default=DEFAULT_MACHINE)
    parser.add_argument("--provider", action="append", choices=PROVIDERS,
                        help="collect only this provider (repeatable)")
    parser.add_argument("--dry-run", action="store_true",
                        help="show which providers have secrets; do not HTTP")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )

    secrets = os.path.abspath(args.secrets)
    out_dir = os.path.abspath(args.out)
    if out_dir.startswith(secrets + os.sep) or secrets.startswith(out_dir + os.sep):
        LOG.error("secrets and out dirs must not overlap")
        return 2
    if "/var/www/" in secrets.replace("\\", "/"):
        LOG.error("secrets must not live under the web root")
        return 2

    try:
        stores = load_secrets(secrets)
    except CollectError as error:
        LOG.error("%s", error)
        return 2

    wanted = args.provider or list(PROVIDERS)
    if args.dry_run:
        for provider in wanted:
            store = stores[provider]
            hosts = PROVIDER_HOSTS[provider]
            names = []
            for host in hosts:
                names.extend(store.names_for(host))
            token_names = list(store.tokens)
            LOG.info(
                "%s: cookie_names=%s token_slots=%s",
                provider,
                sorted(set(names)) or "(none)",
                token_names or "(none)",
            )
        return 0

    failures = 0
    for provider in wanted:
        store = stores[provider]
        try:
            fetched = run_one(provider, store, out_dir, args.machine)
            LOG.info("%s: wrote usage-%s.json fetched_at=%s", provider, provider, fetched)
        except CollectError as error:
            failures += 1
            LOG.error("%s: %s — leaving previous JSON", provider, error)
        except Exception as error:
            failures += 1
            LOG.exception("%s: unexpected error — leaving previous JSON", provider)
    # Exit 0 if anything wrote, 1 if all failed (cron still useful either way).
    return 1 if failures == len(wanted) else 0


if __name__ == "__main__":
    sys.exit(main())
