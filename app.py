#!/usr/bin/env python3
"""Tokemon — macOS menu bar + floating overlay app."""

import json
import os
import queue
import re
import subprocess
import threading
import traceback
from pathlib import Path

# Fix TLS CA bundle path inside PyInstaller bundles.
# requests/urllib3 check SSL_CERT_FILE / REQUESTS_CA_BUNDLE at import time;
# those env vars can be unset or inherited with stale paths in a frozen .app,
# so point missing/invalid values at certifi's bundle before importing requests.
try:
    import shutil
    import certifi as _certifi
    _ca_source = Path(_certifi.where())
    _ca = str(_ca_source)
    try:
        # The bundled certifi file lives under dist/Tokemon.app. During local
        # development that bundle can be rebuilt or deleted while Tokemon is
        # still running, so copy the CA bundle to a stable per-user location.
        _stable_ca = Path.home() / ".config" / "tokemon" / "cacert.pem"
        _stable_ca.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_ca_source, _stable_ca)
        _ca = str(_stable_ca)
    except Exception:
        pass
    for _var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        if not os.environ.get(_var) or not Path(os.environ[_var]).exists():
            os.environ[_var] = _ca
except Exception:
    pass

import requests
import rumps
from AppKit import (
    NSBackingStoreBuffered,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSFloatingWindowLevel,
    NSScreen,
    NSTextField,
    NSVisualEffectBlendingModeBehindWindow,
    NSVisualEffectStateActive,
    NSVisualEffectView,
    NSWindow,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorIgnoresCycle,
    NSWindowCollectionBehaviorStationary,
    NSWindowStyleMaskBorderless,
)
from Foundation import NSMakeRect, NSMutableAttributedString, NSOperationQueue

NSVisualEffectMaterialHUDWindow = 6

CONFIG_PATH   = Path.home() / ".config" / "tokemon" / "config.json"
POSITION_PATH = Path.home() / ".config" / "tokemon" / "window_pos.json"
REFRESH_INTERVAL = 60

ROW_H     = 20
PAD_X     = 14
PAD_TOP   = 10
PAD_BOT   = 10
FONT_SIZE = 11.0

COL_WHITE = NSColor.whiteColor()
COL_DIM   = NSColor.colorWithCalibratedWhite_alpha_(0.45, 1.0)
COL_ERROR = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.38, 0.38, 1.0)


def _hex_color(h: str) -> NSColor:
    h = h.lstrip("#")
    r, g, b = int(h[0:2], 16)/255, int(h[2:4], 16)/255, int(h[4:6], 16)/255
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 1.0)


# Colored dot (●) per service id — None = no dot
SERVICE_DOT_COLORS: dict[str, NSColor] = {}   # populated after NSApp init

SERVICE_TYPE_DOT_HEX = {
    "claude_5h":  "#d97757",
    "claude_7d":  "#b86447",
    "openrouter": "#94a3b8",
    "codex":        "#6b95c7",   # muted #024ede
    "codex_7d":     "#5679a6",
    "gemini_5h":    "#7b9be6",
    "gemini_7d":    "#9177c7",
    "gemini_agy_5h": "#5fb3a8",
    "gemini_agy_7d": "#4a9187",
    "claude_agy_5h": "#d4a359",
    "claude_agy_7d": "#b08546",
}

SERVICE_BAR_COLOR_TYPES = {
    "claude_5h",
    "claude_7d",
    "openrouter",
    "codex",
    "codex_7d",
    "gemini_5h",
    "gemini_7d",
    "gemini_agy_5h",
    "gemini_agy_7d",
    "claude_agy_5h",
    "claude_agy_7d",
}


# ─── Service registry ────────────────────────────────────────────────────────
#
# Built-in services always available; extra_services in config adds more.
# Each entry: {"id": str, "label": str, "type": "claude"|"openrouter"|"generic"}
# Generic entries also carry: endpoint, auth {type, token|cookie}, fields {used,limit,reset}

BUILTIN_SERVICES = [
    {"id": "claude_5h",   "label": "Claude 5hr",  "type": "claude_5h"},
    {"id": "claude_7d",   "label": "Claude wk",   "type": "claude_7d"},
    {"id": "gemini_5h",   "label": "Gemini-app 5hr", "type": "gemini_5h"},
    {"id": "gemini_7d",   "label": "Gemini-app wk",  "type": "gemini_7d"},
    {"id": "gemini_agy_5h", "label": "Gemini 5hr",     "type": "gemini_agy_5h"},
    {"id": "gemini_agy_7d", "label": "Gemini wk",      "type": "gemini_agy_7d"},
    {"id": "claude_agy_5h", "label": "Agy-Claude 5hr", "type": "claude_agy_5h"},
    {"id": "claude_agy_7d", "label": "Agy-Claude wk",  "type": "claude_agy_7d"},
    {"id": "openrouter",  "label": "OpenRouter",  "type": "openrouter"},
]


def _builtin_service_enabled(service_id: str, cfg: dict) -> bool:
    if service_id in {"claude_5h", "claude_7d"}:
        return bool(cfg.get("claude", {}).get("org_id"))
    if service_id in {"gemini_5h", "gemini_7d"}:
        return isinstance(cfg.get("gemini"), dict) and not cfg["gemini"].get("disabled")
    if service_id in {"gemini_agy_5h", "gemini_agy_7d"}:
        # On by default whenever the agy CLI is installed.
        acfg = cfg.get("gemini_agy", {})
        return not acfg.get("disabled") and _agy_path(cfg) is not None
    if service_id in {"claude_agy_5h", "claude_agy_7d"}:
        # On by default whenever the agy CLI is installed.
        acfg = cfg.get("claude_agy", {})
        return not acfg.get("disabled") and _agy_path(cfg) is not None
    if service_id == "openrouter":
        return bool(cfg.get("openrouter", {}).get("api_key"))
    return True


def _slugify_service_id(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug or "codex_account"


def _normalize_codex_accounts(cfg: dict) -> list[dict]:
    accounts: list[dict] = []

    # The primary account can authenticate from the browser's ChatGPT session
    # (see _codex_browser_token), so a "codex" block alone enables it.
    primary = cfg.get("codex")
    if isinstance(primary, dict) and not primary.get("disabled"):
        accounts.append({
            "id": "codex",
            "label": "Codex",
            "bearer_token": primary.get("bearer_token", ""),
            "browser_auth": primary.get("use_browser_session", True),
        })

    used_ids = {acct["id"] for acct in accounts}
    for i, raw in enumerate(cfg.get("codex_accounts", []), start=2):
        if not isinstance(raw, dict):
            continue
        bearer = raw.get("bearer_token", "")
        if not bearer:
            continue
        label = (raw.get("label") or raw.get("name") or f"Codex{i}").strip()
        base_id = raw.get("id") or _slugify_service_id(label)
        svc_id = base_id
        suffix = 2
        while svc_id in used_ids:
            svc_id = f"{base_id}_{suffix}"
            suffix += 1
        used_ids.add(svc_id)
        accounts.append({
            "id": svc_id,
            "label": label,
            "bearer_token": bearer,
            "dot_hex": raw.get("dot_hex"),
        })

    return accounts


def _codex_services(cfg: dict) -> list[dict]:
    accounts = _normalize_codex_accounts(cfg)
    services: list[dict] = []
    for acct in accounts:
        # Codex no longer reports a 5-hour window for this account shape.
        # Keep the parser/fetch logic available, but do not show the row.
        # services.append({
        #     "id": acct["id"],
        #     "label": f'{acct["label"]} 5hr',
        #     "type": "codex",
        #     "account_id": acct["id"],
        #     "dot_hex": acct.get("dot_hex"),
        # })
        services.append({
            "id": f'{acct["id"]}_7d',
            "label": f'{acct["label"]} wk',
            "type": "codex_7d",
            "account_id": acct["id"],
            "dot_hex": acct.get("dot_hex"),
        })
    return services


# Config key → the built-in rows it controls. Rows appear in the order their
# keys appear in config.json; rows enabled without a key (e.g. gemini_agy,
# auto-detected) follow in DEFAULT_SECTION_ORDER.
CONFIG_SECTION_SERVICES = {
    "claude":     ("claude_5h", "claude_7d"),
    "gemini":     ("gemini_5h", "gemini_7d"),
    "gemini_agy": ("gemini_agy_5h", "gemini_agy_7d"),
    "claude_agy": ("claude_agy_5h", "claude_agy_7d"),
    "openrouter": ("openrouter",),
}
DEFAULT_SECTION_ORDER = (
    "claude", "codex", "codex_accounts", "gemini", "gemini_agy", "claude_agy",
    "openrouter", "extra_services",
)


def load_services(cfg: dict) -> list[dict]:
    builtin_services = {
        svc["id"]: svc
        for svc in BUILTIN_SERVICES
        if _builtin_service_enabled(svc["id"], cfg)
    }
    codex_services = _codex_services(cfg)

    def section_rows(key: str) -> list[dict]:
        if key in CONFIG_SECTION_SERVICES:
            return [builtin_services[i] for i in CONFIG_SECTION_SERVICES[key]
                    if i in builtin_services]
        if key == "codex":
            return [s for s in codex_services if s["account_id"] == "codex"]
        if key == "codex_accounts":
            return [s for s in codex_services if s["account_id"] != "codex"]
        if key == "extra_services":
            return list(cfg.get("extra_services", []))
        return []

    sections = [k for k in cfg if k in DEFAULT_SECTION_ORDER]
    sections += [k for k in DEFAULT_SECTION_ORDER if k not in sections]

    seen: set[str] = set()
    services: list[dict] = []
    for key in sections:
        for svc in section_rows(key):
            if svc.get("id") and svc.get("label") and svc["id"] not in seen:
                seen.add(svc["id"])
                services.append({**svc, "type": svc.get("type", "generic")})
    return services


def label_width(services: list[dict]) -> int:
    """Overlay window width: scales with longest service label."""
    longest = max(len(s["label"]) for s in services)
    # "● " (2) + label + "  " (2) + bar (10) + " 74% (15h54m)" (14)
    # Block/circle chars render wider than ASCII; 20px safety margin
    chars = 2 + longest + 2 + 10 + 14
    return PAD_X * 2 + int(chars * 6.8)


def _service_dot_hex(svc: dict) -> str | None:
    return svc.get("dot_hex") or SERVICE_TYPE_DOT_HEX.get(svc.get("type", ""))


def _service_uses_bar_color(svc: dict) -> bool:
    return svc.get("type") in SERVICE_BAR_COLOR_TYPES


# ─── Config ──────────────────────────────────────────────────────────────────

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def ensure_config():
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        example = Path(__file__).parent / "config.example.json"
        if example.exists():
            import shutil
            shutil.copy(example, CONFIG_PATH)


# ─── Service: Claude.ai ──────────────────────────────────────────────────────

CLAUDE_HEADERS = {
    "anthropic-client-platform": "web_claude_ai",
    "anthropic-client-version": "1.0.0",
    "content-type": "application/json",
    "Referer": "https://claude.ai/settings/usage",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
    ),
}


def get_claude_cookie(cfg: dict) -> str | None:
    if manual := cfg.get("claude", {}).get("session_cookie"):
        return manual
    try:
        import browser_cookie3
        for loader_name in cfg.get("claude", {}).get("browsers", ["chrome", "firefox"]):
            try:
                loader = getattr(browser_cookie3, loader_name)
                jar = {c.name: c.value for c in loader(domain_name=".claude.ai")}
                for key in ("sessionKey", "__Secure-next-auth.session-token",
                            "next-auth.session-token"):
                    if key in jar:
                        return f"{key}={jar[key]}"
                if jar:
                    return "; ".join(f"{k}={v}" for k, v in jar.items())
            except Exception:
                continue
    except ImportError:
        pass
    return None


import time as _time
_claude_cache: list = [0.0, {}]   # [timestamp, data]


def fetch_claude(cfg: dict, _svc: dict) -> dict:
    org_id = cfg.get("claude", {}).get("org_id", "")
    if not org_id:
        return {"_error": "no org_id in config", "_unconfigured": True}
    cookie = get_claude_cookie(cfg)
    if not cookie:
        return {"_error": "open claude.ai in Chrome first", "_unconfigured": True}
    headers = {**CLAUDE_HEADERS, "Cookie": cookie}
    for h in ("anthropic-anonymous-id", "anthropic-device-id"):
        if val := cfg.get("claude", {}).get(h):
            headers[h] = val
    try:
        r = requests.get(
            f"https://claude.ai/api/organizations/{org_id}/usage",
            headers=headers, timeout=10,
        )
        r.raise_for_status()
        result = r.json()
        _claude_cache[0] = _time.monotonic()
        _claude_cache[1] = result
        return result
    except requests.HTTPError as e:
        return {"_error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"_error": str(e)[:50]}


def fetch_claude_cached(cfg: dict, _svc: dict) -> dict:
    """Return cached Claude usage; re-fetch only if cache is older than 55s."""
    if _time.monotonic() - _claude_cache[0] < 55 and _claude_cache[1]:
        return _claude_cache[1]
    return fetch_claude(cfg, _svc)


def _fmt_reset(iso: str) -> str:
    """'2026-04-11T08:00:00+00:00' → 'in 1w2d' / 'in 6d20h' / 'in 3h 22m'"""
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        secs = int((dt - datetime.now(timezone.utc)).total_seconds())
        if secs < 0:
            return "soon"
        short = _fmt_secs_short(secs)
        return f"in {short}" if short != "now" else "now"
    except Exception:
        return iso[:16]


def _fmt_reset_short(iso: str) -> str:
    """'2026-04-11T08:00:00+00:00' → '1w2d' / '6d20h' / '3h22m' / '45m'"""
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        secs = int((dt - datetime.now(timezone.utc)).total_seconds())
        return _fmt_secs_short(secs)
    except Exception:
        return "?"


def _fmt_reset_human_short(text: str) -> str:
    """'Apr 18, 2026 2:14 PM' → '7d3h' / '3h22m'."""
    try:
        from datetime import datetime
        dt = datetime.strptime(text.strip(), "%b %d, %Y %I:%M %p")
        return _fmt_secs_short(int(dt.timestamp() - _time.time()))
    except Exception:
        return "?"


def _codex_reset_strings(data: dict) -> tuple[str, str]:
    """Return (short, long) reset strings from whichever Codex field is present."""
    pw = (data.get("rate_limit") or {}).get("primary_window") or {}
    raw = (
        pw.get("reset_after_seconds"),
        pw.get("reset_at"),
        pw.get("resets_at"),
        pw.get("resets"),
        (data.get("rate_limit") or {}).get("reset_at"),
        (data.get("rate_limit") or {}).get("resets_at"),
        data.get("reset_at"),
        data.get("resets_at"),
    )

    secs = next((v for v in raw if isinstance(v, (int, float))), None)
    if secs is not None:
        short = _fmt_secs_short(int(secs))
        return short, f"in {short}" if short != "now" else "now"

    text = next((v for v in raw if isinstance(v, str) and v.strip()), "")
    if not text:
        return "", ""

    short = _fmt_reset_short(text)
    if short != "?":
        return short, _fmt_reset(text)

    short = _fmt_reset_human_short(text)
    if short != "?":
        return short, text

    return "", text


def _codex_windows(data: dict) -> list[dict]:
    rate_limit = data.get("rate_limit") or {}
    windows: list[dict] = []
    for key in ("primary_window", "secondary_window"):
        win = rate_limit.get(key)
        if isinstance(win, dict):
            windows.append(win)

    for item in data.get("additional_rate_limits") or []:
        rl = item.get("rate_limit") if isinstance(item, dict) else None
        if not isinstance(rl, dict):
            continue
        for key in ("primary_window", "secondary_window"):
            win = rl.get(key)
            if isinstance(win, dict):
                windows.append(win)

    return windows


def _codex_window(data: dict, target_seconds: int) -> dict:
    candidates = [
        win for win in _codex_windows(data)
        if isinstance(win.get("limit_window_seconds"), (int, float))
    ]
    if not candidates:
        return {}
    return min(candidates, key=lambda win: abs(int(win["limit_window_seconds"]) - target_seconds))


def _codex_reset_from_window(win: dict) -> tuple[str, str]:
    reset_after = win.get("reset_after_seconds")
    if isinstance(reset_after, (int, float)):
        reset_str = _fmt_secs_short(int(reset_after))
        return reset_str, f"in {reset_str}" if reset_str != "now" else "now"

    reset_at = win.get("reset_at") or win.get("resets_at") or win.get("resets")
    if isinstance(reset_at, (int, float)):
        reset_str = _fmt_secs_short(int(reset_at - _time.time()))
        return reset_str, f"in {reset_str}" if reset_str != "now" else "now"

    return "", ""


def _claude_common(data: dict) -> tuple[bool, str]:
    """Returns (has_error, error_msg). Call at top of each split parser."""
    if data.get("_unconfigured") or data.get("_error"):
        return True, data.get("_error", "not configured")
    return False, ""


def parse_claude_5h(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    err, msg = _claude_common(data)
    if err:
        return f"✗ {msg}", "–", [f"Error: {msg}"]
    fh  = data.get("five_hour") or {}
    pct = fh.get("utilization")
    if pct is None:
        return "no data", "–", []
    rst_short = _fmt_reset_short(fh["resets_at"]) if fh.get("resets_at") else ""
    rst_long  = _fmt_reset(fh["resets_at"])       if fh.get("resets_at") else ""
    bar_lbl = f"{_bar(int(pct))} {int(pct)}% ({rst_short})" if rst_short else f"{_bar(int(pct))} {int(pct)}%"
    return bar_lbl, f"C↑{int(pct)}%", [f"{_bar(int(pct))} {int(pct)}%  {rst_long}"]


def parse_claude_7d(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    err, msg = _claude_common(data)
    if err:
        return f"✗ {msg}", "–", [f"Error: {msg}"]
    sd  = data.get("seven_day") or {}
    pct = sd.get("utilization")
    if pct is None:
        return "no data", "–", []
    rst_short = _fmt_reset_short(sd["resets_at"]) if sd.get("resets_at") else ""
    rst_long  = _fmt_reset(sd["resets_at"])       if sd.get("resets_at") else ""
    bar_lbl = f"{_bar(int(pct))} {int(pct)}% ({rst_short})" if rst_short else f"{_bar(int(pct))} {int(pct)}%"
    return bar_lbl, f"C↗{int(pct)}%", [f"{_bar(int(pct))} {int(pct)}%  {rst_long}"]


# ─── Service: OpenRouter ─────────────────────────────────────────────────────

def fetch_openrouter(cfg: dict, _svc: dict) -> dict:
    key = cfg.get("openrouter", {}).get("api_key", "")
    if not key:
        return {"_error": "no api_key in config", "_unconfigured": True}
    headers = {"Authorization": f"Bearer {key}"}
    try:
        # Key metadata (usage + optional spending limit)
        r1 = requests.get("https://openrouter.ai/api/v1/auth/key",
                          headers=headers, timeout=10)
        r1.raise_for_status()
        data = r1.json().get("data", r1.json())

        # Credit balance (prepaid accounts) — may 404 on free tier, that's fine
        try:
            r2 = requests.get("https://openrouter.ai/api/v1/credits",
                              headers=headers, timeout=10)
            if r2.ok:
                credits = r2.json()
                # Response shape: {"data": {"total_credits": X, "total_usage": Y}}
                #                 or {"total_credits": X, ...}
                cd = credits.get("data", credits)
                data["_credits_total"] = cd.get("total_credits")
                data["_credits_usage"] = cd.get("total_usage")
        except Exception:
            pass

        return data
    except requests.HTTPError as e:
        return {"_error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"_error": str(e)[:50]}


def parse_openrouter(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    if data.get("_unconfigured"):
        return "not configured", "–", ["Set api_key in config"]
    if err := data.get("_error"):
        return f"✗ {err}", "✗", [f"Error: {err}"]

    key_label = data.get("label", "")
    details   = ([f"Key: {key_label}"] if key_label else [])

    # Prefer prepaid credit balance if available
    total   = data.get("_credits_total")
    cr_used = data.get("_credits_usage")
    if total is not None and cr_used is not None:
        remaining = total - cr_used
        pct_used  = int(100 * cr_used / total) if total else 0
        return (
            f"{_bar(100)} ${remaining:.2f}",
            f"OR ${remaining:.2f}",
            [f"Remaining: ${remaining:.4f}", f"Used: ${cr_used:.4f} / ${total:.4f}"] + details,
        )
    if total is not None:
        return f"${total:.4f} credits", f"OR ${total:.4f}", [f"Credits: ${total:.4f}"] + details

    # Fall back to key-level usage/limit
    usage = data.get("usage")
    limit = data.get("limit")
    if limit:
        remaining = limit - (usage or 0)
        pct_used  = int(100 * (usage or 0) / limit)
        return (
            f"{_bar(pct_used)} ${remaining:.2f}",
            f"OR ${remaining:.2f}",
            [f"Remaining: ${remaining:.4f}", f"Used: ${usage:.4f} / ${limit:.4f}"] + details,
        )
    if usage is not None:
        return f"${usage:.4f} used", f"OR ${usage:.4f}", [f"Used: ${usage:.4f}  (no limit)"] + details
    return "? (see details)", "OR ?", [f"Raw: {json.dumps(data)[:80]}"]


# ─── Service: Generic (config-driven) ────────────────────────────────────────
#
# Config shape for an extra_services entry:
#   {
#     "id":       "codex",
#     "label":    "Codex",
#     "type":     "generic",
#     "endpoint": "https://...",
#     "auth":     {"type": "bearer", "token": "sk-..."},
#                  or  {"type": "cookie", "value": "session=..."}
#     "fields":  {            <- dot-notation paths into the JSON response
#       "used":   "usage",
#       "limit":  "limit",
#       "reset":  "reset_at",
#       "unit":   "$"         <- optional prefix/suffix hint: "$" or "tok"
#     }
#   }

def fetch_generic(cfg: dict, svc: dict) -> dict:
    endpoint = svc.get("endpoint", "")
    if not endpoint:
        return {"_error": "no endpoint", "_unconfigured": True}
    headers = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}
    auth = svc.get("auth", {})
    if auth.get("type") == "bearer":
        headers["Authorization"] = f"Bearer {auth.get('token', '')}"
    elif auth.get("type") == "cookie":
        headers["Cookie"] = auth.get("value", "")
    try:
        r = requests.get(endpoint, headers=headers, timeout=10)
        r.raise_for_status()
        return r.json()
    except requests.HTTPError as e:
        return {"_error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"_error": str(e)[:50]}


def _dot_get(data: dict, path: str):
    """Traverse dot-notation path: 'data.usage' → data['data']['usage']."""
    val = data
    for part in path.split("."):
        if not isinstance(val, dict):
            return None
        val = val.get(part)
    return val


def parse_generic(data: dict, svc: dict) -> tuple[str, str, list[str]]:
    if data.get("_unconfigured"):
        return "not configured", "–", [f"Set endpoint in config ({svc['id']})"]
    if err := data.get("_error"):
        return f"✗ {err}", "✗", [f"Error: {err}"]

    fields = svc.get("fields", {})
    unit   = fields.get("unit", "")          # "$" → dollar prefix, else suffix
    used   = _dot_get(data, fields["used"])   if "used"  in fields else None
    limit  = _dot_get(data, fields["limit"])  if "limit" in fields else None
    reset  = _dot_get(data, fields["reset"])  if "reset" in fields else None

    def fmt_val(v):
        if v is None:
            return "?"
        if unit == "$":
            return f"${float(v):.2f}"
        if unit:
            return f"{_n(v)} {unit}"
        return _n(v)

    short = svc["label"][:3].upper()

    if limit and used is not None:
        try:
            pct = int(100 * float(used) / float(limit))
            bar_lbl = f"{_bar(pct)} {fmt_val(limit - used if unit == '$' else used)}"
            mb_lbl  = f"{short} {pct}%"
            details = [f"Used: {fmt_val(used)} / {fmt_val(limit)}"]
        except (TypeError, ZeroDivisionError):
            bar_lbl, mb_lbl, details = fmt_val(used), short, [f"Used: {fmt_val(used)}"]
    elif used is not None:
        bar_lbl = fmt_val(used)
        mb_lbl  = f"{short} {fmt_val(used)}"
        details = [f"Used: {fmt_val(used)}"]
    else:
        return "? (see details)", f"{short} ?", [f"Raw: {json.dumps(data)[:80]}"]

    if reset:
        details.append(f"Resets: {reset}")
    return bar_lbl, mb_lbl, details


# ─── Service: Codex ─────────────────────────────────────────────────────────

_codex_browser_token: list = [0.0, ""]   # [expiry epoch secs, access token]


def _jwt_exp(token: str) -> float:
    import base64
    try:
        payload = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(payload + "==")).get("exp", 0))
    except Exception:
        return 0.0


def _get_codex_browser_token(cfg: dict, force: bool = False) -> str:
    """Mint a ChatGPT access token from the browser's chatgpt.com login cookie.

    chatgpt.com/api/auth/session returns a short-lived (~days) accessToken for
    the signed-in session; cache it until shortly before it expires.
    """
    if not force and _codex_browser_token[1] and _time.time() < _codex_browser_token[0] - 300:
        return _codex_browser_token[1]
    try:
        import browser_cookie3
    except ImportError:
        return ""
    for loader_name in cfg.get("codex", {}).get("browsers", ["chrome", "firefox"]):
        try:
            jar = getattr(browser_cookie3, loader_name)(domain_name="chatgpt.com")
            if not any(c.name.startswith("__Secure-next-auth.session-token") for c in jar):
                continue
            r = requests.get(
                "https://chatgpt.com/api/auth/session",
                cookies=jar,
                headers={"User-Agent": CLAUDE_HEADERS["User-Agent"], "Accept": "application/json"},
                timeout=10,
            )
            token = r.json().get("accessToken", "") if r.ok else ""
            if token:
                _codex_browser_token[0] = _jwt_exp(token) or (_time.time() + 3600)
                _codex_browser_token[1] = token
                return token
        except Exception:
            continue
    return ""


def _codex_usage_request(bearer: str) -> requests.Response:
    return requests.get(
        "https://chatgpt.com/backend-api/wham/usage",
        headers={
            "Authorization": f"Bearer {bearer}",
            "Referer": "https://chatgpt.com/codex/cloud/settings/usage",
            "x-openai-target-path": "/backend-api/wham/usage",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        },
        timeout=10,
    )


def fetch_codex(cfg: dict, _svc: dict) -> dict:
    account_id = _svc.get("account_id", "codex")
    account = next((a for a in _normalize_codex_accounts(cfg) if a["id"] == account_id), {})
    use_browser = bool(account.get("browser_auth"))
    bearer = _get_codex_browser_token(cfg) if use_browser else ""
    bearer = bearer or account.get("bearer_token", "")
    if not bearer:
        hint = "sign in to chatgpt.com in Chrome" if use_browser else "no bearer_token in config"
        return {"_error": hint, "_unconfigured": True}
    try:
        r = _codex_usage_request(bearer)
        if r.status_code == 401 and use_browser:
            # Cached browser token revoked early (e.g. re-login): mint a new one.
            fresh = _get_codex_browser_token(cfg, force=True)
            if fresh and fresh != bearer:
                r = _codex_usage_request(fresh)
        r.raise_for_status()
        return r.json()
    except requests.HTTPError as e:
        return {"_error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"_error": str(e)[:50]}


def _fmt_secs_short(secs: int) -> str:
    """604428 → '1w2d' / '6d20h' / '3h20m'"""
    if secs <= 0:
        return "now"
    d, rem = divmod(int(secs), 86400)
    h, m   = divmod(rem // 60, 60)
    w, d   = divmod(d, 7)
    if w:
        return f"{w}w{d}d" if d else f"{w}w"
    if d:
        return f"{d}d{h}h" if h else f"{d}d"
    return f"{h}h{m}m" if m else f"{h}h"


def parse_codex(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    if data.get("_unconfigured"):
        return "not configured", "–", ["Set a Codex bearer token in config"]
    if err := data.get("_error"):
        return f"✗ {err}", "✗", [f"Error: {err}"]

    plan  = data.get("plan_type", "?")
    pw    = _codex_window(data, 5 * 60 * 60)
    pct   = pw.get("used_percent")

    window_seconds = pw.get("limit_window_seconds")
    if pct is None or not isinstance(window_seconds, (int, float)) or int(window_seconds) > 24 * 60 * 60:
        return f"({plan}) no 5hr", "CX –", [f"Plan: {plan}", "No 5-hour window in response"]

    reset_str, reset_long = _codex_reset_from_window(pw)
    bar       = _bar(int(pct))
    bar_lbl   = f"{bar} {int(pct)}% ({reset_str})" if reset_str else f"{bar} {int(pct)}%"
    mb_lbl    = f"CX {int(pct)}%"
    details   = [f"{bar} {int(pct)}%  ↺{reset_long}" if reset_long else f"{bar} {int(pct)}%",
                 f"Plan: {plan}"]
    data["_display_label"] = _svc.get("label", "Codex 5hr")
    return bar_lbl, mb_lbl, details


def parse_codex_7d(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    if data.get("_unconfigured"):
        return "not configured", "–", ["Set a Codex bearer token in config"]
    if err := data.get("_error"):
        return f"✗ {err}", "✗", [f"Error: {err}"]

    plan  = data.get("plan_type", "?")
    sw    = _codex_window(data, 7 * 24 * 60 * 60)
    pct   = sw.get("used_percent")

    window_seconds = sw.get("limit_window_seconds")
    if pct is None or not isinstance(window_seconds, (int, float)) or int(window_seconds) < 24 * 60 * 60:
        return f"({plan}) ?", "CX ?", [f"Plan: {plan}", "No weekly window in response"]

    reset_str, reset_long = _codex_reset_from_window(sw)
    bar         = _bar(int(pct))
    bar_lbl     = f"{bar} {int(pct)}% ({reset_str})" if reset_str else f"{bar} {int(pct)}%"
    mb_lbl      = f"CX↗{int(pct)}%"
    details     = [f"{bar} {int(pct)}%  ↺{reset_long}" if reset_long else f"{bar} {int(pct)}%",
                   f"Plan: {plan}"]
    data["_display_label"] = _svc.get("label", "Codex wk")
    return bar_lbl, mb_lbl, details


# ─── Service: Gemini ────────────────────────────────────────────────────────
#
# gemini.google.com/usage server-renders its Relay preload into the HTML, so a
# plain GET with the user's Google cookies returns the usage JSON inline
# (backslash-escaped inside a script string):
#   "getUsageInfo":{"subscriptionTier":"TIER2","pools":[
#     {"poolType":"GXU_WEEKLY","percentageUsed":0.0,"remainingCredits":"967680",
#      "gxu":{"windowRefreshesAt":"2026-12-08T15:01:25.408425Z"}},
#     {"poolType":"GXU_FIVE_HOURLY", ...}]}

GEMINI_USAGE_URL = "https://gemini.google.com/usage"
_gemini_cache: list = [0.0, {}]   # [timestamp, data]


def _gemini_cookies(cfg: dict):
    """Manual cookie header string, or a CookieJar read from the browser."""
    gcfg = cfg.get("gemini", {})
    if manual := gcfg.get("session_cookie"):
        return manual
    try:
        import browser_cookie3
    except ImportError:
        return None
    for loader_name in gcfg.get("browsers", ["chrome", "firefox"]):
        try:
            jar = getattr(browser_cookie3, loader_name)(domain_name="google.com")
            if any(c.name in ("__Secure-1PSID", "SID") for c in jar):
                return jar
        except Exception:
            continue
    return None


def _extract_json_array(text: str, start: int):
    """Return the JSON array beginning at text[start] ('['), bracket-matched."""
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i + 1])
    return None


def _parse_gemini_usage_html(html: str) -> dict:
    idx = html.find("getUsageInfo")
    if idx == -1:
        return {"_error": "usage not in page — signed in?"}
    # The preload is a JSON string embedded in JSON (possibly nested), so
    # collapse any run of backslashes before a quote to a bare quote.
    chunk = re.sub(r'\\+"', '"', html[idx: idx + 6000])
    tier = re.search(r'"subscriptionTier":"(\w+)"', chunk)
    p = chunk.find('"pools":[')
    if p == -1:
        return {"_error": "no usage pools in page"}
    pools = _extract_json_array(chunk, p + len('"pools":'))
    if not isinstance(pools, list):
        return {"_error": "could not parse usage pools"}
    return {
        "tier": tier.group(1) if tier else "",
        "pools": {pool.get("poolType"): pool for pool in pools if isinstance(pool, dict)},
    }


def fetch_gemini(cfg: dict, _svc: dict) -> dict:
    cookies = _gemini_cookies(cfg)
    if not cookies:
        return {"_error": "sign in to gemini.google.com in Chrome", "_unconfigured": True}
    headers = {
        "User-Agent": CLAUDE_HEADERS["User-Agent"],
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    kwargs = {"headers": headers, "timeout": 15, "allow_redirects": True}
    if isinstance(cookies, str):
        headers["Cookie"] = cookies
    else:
        kwargs["cookies"] = cookies
    try:
        r = requests.get(GEMINI_USAGE_URL, **kwargs)
        r.raise_for_status()
        if "accounts.google.com" in r.url:
            return {"_error": "signed out of Google"}
        result = _parse_gemini_usage_html(r.text)
        if not result.get("_error"):
            _gemini_cache[0] = _time.monotonic()
            _gemini_cache[1] = result
        return result
    except requests.HTTPError as e:
        return {"_error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"_error": str(e)[:50]}


def fetch_gemini_cached(cfg: dict, _svc: dict) -> dict:
    """Both Gemini-app rows share one page fetch per refresh cycle."""
    if _time.monotonic() - _gemini_cache[0] < 55 and _gemini_cache[1]:
        return _gemini_cache[1]
    return fetch_gemini(cfg, _svc)


def _parse_gemini_pool(data: dict, pool_type: str, mb_prefix: str) -> tuple[str, str, list[str]]:
    if data.get("_unconfigured") or data.get("_error"):
        msg = data.get("_error", "not configured")
        return f"✗ {msg}", "–", [f"Error: {msg}"]
    pool = (data.get("pools") or {}).get(pool_type)
    if not pool or pool.get("percentageUsed") is None:
        return "no data", "–", [f"No {pool_type} pool in response"]
    # percentageUsed is a 0–1 fraction; the web UI shows round(x * 100).
    pct = int(round(float(pool["percentageUsed"]) * 100))
    refresh = (pool.get("gxu") or {}).get("windowRefreshesAt", "")
    rst_short = _fmt_reset_short(refresh) if refresh else ""
    rst_long  = _fmt_reset(refresh) if refresh else ""
    bar = _bar(pct)
    bar_lbl = f"{bar} {pct}% ({rst_short})" if rst_short else f"{bar} {pct}%"
    details = [f"{bar} {pct}%  {rst_long}".rstrip()]
    if data.get("tier"):
        details.append(f"Tier: {data['tier']}")
    return bar_lbl, f"{mb_prefix}{pct}%", details


def parse_gemini_5h(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    return _parse_gemini_pool(data, "GXU_FIVE_HOURLY", "G↑")


def parse_gemini_7d(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    return _parse_gemini_pool(data, "GXU_WEEKLY", "G↗")


# ─── Service: Antigravity CLI (agy) ─────────────────────────────────────────
#
# Antigravity CLI quota, as reported by `agy usage --json`. That is separate
# from the gemini.google.com/usage (GXU) pools. The JSON's command.data.groups
# holds per-model-group buckets, e.g. for "Gemini Models" and
# "Claude and GPT models":
#   {"id":"gemini-5h","window":"5h","remaining_fraction":0.79,
#    "reset_time":"2026-12-07T00:05:51Z"}
#   {"id":"gemini-weekly","window":"weekly", ...}
#   {"id":"3p-5h","window":"5h", ...}
#   {"id":"3p-weekly","window":"weekly", ...}

_agy_cache: list = [0.0, {}]   # [timestamp, data]
_AGY_FALLBACK_PATHS = ["~/.local/bin/agy", "/opt/homebrew/bin/agy", "/usr/local/bin/agy"]


def _agy_path(cfg: dict) -> str | None:
    """The agy binary: gemini_agy/claude_agy agy_path, then PATH, then common install dirs.

    A Finder-launched app gets a minimal PATH, so the fallbacks matter."""
    import shutil
    if manual := (cfg.get("gemini_agy", {}).get("agy_path")
                  or cfg.get("claude_agy", {}).get("agy_path")):
        return os.path.expanduser(manual)
    if found := shutil.which("agy"):
        return found
    for p in _AGY_FALLBACK_PATHS:
        p = os.path.expanduser(p)
        if os.access(p, os.X_OK):
            return p
    return None


def fetch_gemini_agy(cfg: dict, _svc: dict) -> dict:
    agy = _agy_path(cfg)
    if not agy:
        return {"_error": "agy CLI not found", "_unconfigured": True}
    try:
        proc = subprocess.run(
            [agy, "usage", "--json"],
            capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"_error": "agy usage timed out"}
    except Exception as e:
        return {"_error": str(e)[:50]}
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        msg = (proc.stderr or proc.stdout).strip().splitlines()
        return {"_error": (msg[-1] if msg else f"agy exit {proc.returncode}")[:50]}
    if payload.get("status") != "SUCCESS":
        return {"_error": str(payload.get("error") or payload.get("status") or "agy failed")[:50]}
    buckets = {}
    for group in ((payload.get("command") or {}).get("data") or {}).get("groups", []):
        for b in group.get("buckets", []):
            if b.get("id"):
                buckets[b["id"]] = {**b, "group": group.get("name", "")}
    if not buckets:
        return {"_error": "no quota buckets from agy"}
    result = {"buckets": buckets}
    _agy_cache[0] = _time.monotonic()
    _agy_cache[1] = result
    return result


def fetch_gemini_agy_cached(cfg: dict, _svc: dict) -> dict:
    """All agy rows share one `agy usage` run per refresh cycle."""
    if _time.monotonic() - _agy_cache[0] < 55 and _agy_cache[1]:
        return _agy_cache[1]
    return fetch_gemini_agy(cfg, _svc)


def _parse_gemini_bucket(data: dict, bucket_id: str, mb_prefix: str) -> tuple[str, str, list[str]]:
    if data.get("_unconfigured") or data.get("_error"):
        msg = data.get("_error", "not configured")
        return f"✗ {msg}", "–", [f"Error: {msg}"]
    bucket = (data.get("buckets") or {}).get(bucket_id)
    if not bucket or bucket.get("remaining_fraction") is None:
        return "no data", "–", [f"No {bucket_id} bucket from agy usage"]
    pct = int(round((1 - float(bucket["remaining_fraction"])) * 100))
    reset = bucket.get("reset_time") or ""
    if reset.startswith("1970"):   # untouched window: agy reports epoch
        reset = ""
    rst_short = _fmt_reset_short(reset) if reset else ""
    rst_long  = _fmt_reset(reset) if reset else ""
    bar = _bar(pct)
    bar_lbl = f"{bar} {pct}% ({rst_short})" if rst_short else f"{bar} {pct}%"
    details = [f"{bar} {pct}%  {rst_long}".rstrip()]
    if bucket.get("group"):
        details.append(f"Group: {bucket['group']}")
    return bar_lbl, f"{mb_prefix}{pct}%", details


def parse_gemini_agy_5h(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    return _parse_gemini_bucket(data, "gemini-5h", "A↑")


def parse_gemini_agy_7d(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    return _parse_gemini_bucket(data, "gemini-weekly", "A↗")


def parse_claude_agy_5h(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    return _parse_gemini_bucket(data, "3p-5h", "AC↑")


def parse_claude_agy_7d(data: dict, _svc: dict) -> tuple[str, str, list[str]]:
    return _parse_gemini_bucket(data, "3p-weekly", "AC↗")


# ─── Dispatch table ──────────────────────────────────────────────────────────

HANDLERS = {
    "claude_5h":   (fetch_claude_cached, parse_claude_5h),
    "claude_7d":   (fetch_claude_cached, parse_claude_7d),
    "openrouter":  (fetch_openrouter,    parse_openrouter),
    "codex":        (fetch_codex,        parse_codex),
    "codex_7d":     (fetch_codex,        parse_codex_7d),
    "gemini_5h":    (fetch_gemini_cached, parse_gemini_5h),
    "gemini_7d":    (fetch_gemini_cached, parse_gemini_7d),
    "gemini_agy_5h": (fetch_gemini_agy_cached, parse_gemini_agy_5h),
    "gemini_agy_7d": (fetch_gemini_agy_cached, parse_gemini_agy_7d),
    "claude_agy_5h": (fetch_gemini_agy_cached, parse_claude_agy_5h),
    "claude_agy_7d": (fetch_gemini_agy_cached, parse_claude_agy_7d),
    "generic":     (fetch_generic,       parse_generic),
}


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _pick(d: dict, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _bar(pct: int, w: int = 6) -> str:
    filled = round(max(0, min(pct, 100)) / 100 * w)
    return "▕" + "█" * filled + "░" * (w - filled) + "▏"


def _n(n) -> str:
    if isinstance(n, float): return f"{n:,.2f}"
    if isinstance(n, int):   return f"{n:,}"
    return str(n)


def _on_main(fn):
    NSOperationQueue.mainQueue().addOperationWithBlock_(fn)


# ─── Overlay window ──────────────────────────────────────────────────────────

def _make_label(frame, text: str, color=None) -> NSTextField:
    lbl = NSTextField.alloc().initWithFrame_(frame)
    lbl.setEditable_(False)
    lbl.setBordered_(False)
    lbl.setDrawsBackground_(False)
    lbl.setSelectable_(False)
    lbl.setStringValue_(text)
    lbl.setTextColor_(color or COL_WHITE)
    lbl.setFont_(NSFont.monospacedSystemFontOfSize_weight_(FONT_SIZE, 0.0))
    return lbl


class DraggableWindow(NSWindow):
    def mouseDown_(self, event):
        pass

    def mouseDragged_(self, event):
        self.performWindowDragWithEvent_(event)

    def mouseUp_(self, event):
        origin = self.frame().origin
        try:
            POSITION_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(POSITION_PATH, "w") as f:
                json.dump({"x": origin.x, "y": origin.y}, f)
        except Exception:
            pass


class Overlay:
    def __init__(self, services: list[dict]):
        self._services = services
        self._services_by_id = {svc["id"]: svc for svc in services}
        self._label_col_w = max(len(s["label"]) for s in services)
        win_w = label_width(services)
        win_h = PAD_TOP + len(services) * ROW_H + PAD_BOT
        x, y  = self._initial_position(win_w)

        win = DraggableWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, win_w, win_h),
            NSWindowStyleMaskBorderless,
            NSBackingStoreBuffered,
            False,
        )
        win.setBackgroundColor_(NSColor.clearColor())
        win.setOpaque_(False)
        win.setHasShadow_(True)
        win.setLevel_(NSFloatingWindowLevel)
        win.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorStationary
            | NSWindowCollectionBehaviorIgnoresCycle
        )

        bg = NSVisualEffectView.alloc().initWithFrame_(NSMakeRect(0, 0, win_w, win_h))
        bg.setMaterial_(NSVisualEffectMaterialHUDWindow)
        bg.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
        bg.setState_(NSVisualEffectStateActive)
        bg.setWantsLayer_(True)
        bg.layer().setCornerRadius_(0)
        bg.layer().setMasksToBounds_(True)
        win.setContentView_(bg)
        win.setAlphaValue_(0.93)

        # Build dot color table now that NSApp is initialised
        for svc in services:
            if hex_val := _service_dot_hex(svc):
                SERVICE_DOT_COLORS[svc["id"]] = _hex_color(hex_val)

        self._labels: dict[str, NSTextField] = {}
        for i, svc in enumerate(services):
            y_pos = win_h - PAD_TOP - (i + 1) * ROW_H
            padded = svc["label"].ljust(self._label_col_w)
            lbl = _make_label(
                NSMakeRect(PAD_X, y_pos, win_w - PAD_X * 2, ROW_H),
                f"● {padded}  · · ·",
                COL_DIM,
            )
            bg.addSubview_(lbl)
            self._labels[svc["id"]] = lbl

        win.orderFrontRegardless()
        self._win = win

    def update_row(self, svc_id: str, text: str, state: str = "ok",
                   display_label: str | None = None):
        if svc_id not in self._labels:
            return
        text_color = {"ok": COL_WHITE, "error": COL_ERROR, "unconfigured": COL_DIM}[state]
        svc         = self._services_by_id[svc_id]
        label_name  = display_label or svc["label"]
        padded      = label_name.ljust(self._label_col_w)
        full        = f"● {padded}  {text}"
        dot_color   = SERVICE_DOT_COLORS.get(svc_id)
        lbl         = self._labels[svc_id]

        if dot_color:
            font     = NSFont.monospacedSystemFontOfSize_weight_(FONT_SIZE, 0.0)
            astr     = NSMutableAttributedString.alloc().initWithString_(full)
            full_rng = (0, len(full))
            astr.addAttribute_value_range_(NSFontAttributeName,            font,       full_rng)
            astr.addAttribute_value_range_(NSForegroundColorAttributeName, text_color, full_rng)
            astr.addAttribute_value_range_(NSForegroundColorAttributeName, dot_color,  (0, 1))
            if _service_uses_bar_color(svc) and text.startswith("▕"):
                bar_end = text.find(" ")
                if bar_end == -1:
                    bar_end = len(text)
                text_start = len(full) - len(text)
                astr.addAttribute_value_range_(
                    NSForegroundColorAttributeName,
                    dot_color,
                    (text_start, bar_end),
                )
            lbl.setAttributedStringValue_(astr)
        else:
            lbl.setStringValue_(full)
            lbl.setTextColor_(text_color)

    def toggle(self):
        if self._win.isVisible():
            self._win.orderOut_(None)
        else:
            self._win.orderFrontRegardless()

    @property
    def visible(self) -> bool:
        return self._win.isVisible()

    @staticmethod
    def _initial_position(win_w: int) -> tuple[float, float]:
        try:
            pos = json.loads(POSITION_PATH.read_text())
            return pos["x"], pos["y"]
        except Exception:
            pass
        sr = NSScreen.mainScreen().visibleFrame()
        return sr.origin.x + sr.size.width - win_w - 20, sr.origin.y + 20


# ─── Rumps app ───────────────────────────────────────────────────────────────

class TokemonApp(rumps.App):
    def __init__(self):
        cfg = load_config()
        self._services = load_services(cfg)

        self._svc_items: dict[str, list[rumps.MenuItem]] = {
            svc["id"]: [
                rumps.MenuItem(f"  {svc['label']}  loading…"),
                rumps.MenuItem(f"  {svc['label']}  —"),
            ]
            for svc in self._services
        }
        self._toggle_item = rumps.MenuItem("Hide overlay", callback=self.toggle_overlay)

        menu = []
        for svc in self._services:
            menu += self._svc_items[svc["id"]]
            menu.append(None)
        menu += [
            self._toggle_item,
            rumps.MenuItem("Refresh now",  callback=self.refresh_now),
            rumps.MenuItem("Edit config…", callback=self.open_config),
            None,
            rumps.MenuItem("Quit", callback=self._quit),
        ]

        super().__init__(name="Tokemon", title="⬡", menu=menu, quit_button=None)
        ensure_config()

        self._overlay = None  # created on first _apply_pending tick
        self._pending = queue.Queue()
        self._inited = False

    def _quit(self, _):
        if self._overlay is not None:
            self._overlay._win.orderOut_(None)
        rumps.quit_application()

    @rumps.timer(1)
    def _apply_pending(self, _):
        """Runs on rumps' main thread — safe for all UI work."""
        if not self._inited:
            self._inited = True
            try:
                self._overlay = Overlay(self._services)
            except Exception:
                traceback.print_exc()
            threading.Thread(target=self._fetch_all, daemon=True).start()
            return

        try:
            updates = self._pending.get_nowait()
        except queue.Empty:
            return

        for svc_id, bar_lbl, mb_lbl, state, details, svc, disp_label in updates:
            if self._overlay is not None:
                self._overlay.update_row(svc_id, bar_lbl, state, display_label=disp_label)
            if svc_id in self._svc_items:
                items = self._svc_items[svc_id]
                items[0].title = f"  {svc['label']}  {mb_lbl}"
                detail_text = "  " + "   ".join(d for d in details if d) if details else "  —"
                items[1].title = detail_text[:70]

    @rumps.timer(REFRESH_INTERVAL)
    def on_tick(self, _):
        threading.Thread(target=self._fetch_all, daemon=True).start()

    def refresh_now(self, _):
        threading.Thread(target=self._fetch_all, daemon=True).start()

    def toggle_overlay(self, _):
        if self._overlay is None:
            return
        self._overlay.toggle()
        self._toggle_item.title = "Hide overlay" if self._overlay.visible else "Show overlay"

    def open_config(self, _):
        ensure_config()
        subprocess.run(["open", str(CONFIG_PATH)])

    def _fetch_all(self):
        cfg      = load_config()
        services = load_services(cfg)   # pick up any config changes
        updates  = []

        for svc in services:
            svc_id   = svc["id"]
            svc_type = svc.get("type", "generic")
            fetcher, parser = HANDLERS.get(svc_type, HANDLERS["generic"])
            try:
                data                     = fetcher(cfg, svc)
                bar_lbl, mb_lbl, details = parser(data, svc)
                unconfigured             = bool(data.get("_unconfigured"))
                is_error                 = bool(data.get("_error")) and not unconfigured
            except Exception:
                bar_lbl, mb_lbl = "✗ crash", "✗"
                details         = [traceback.format_exc().splitlines()[-1][:60]]
                unconfigured    = False
                is_error        = True

            state = "error" if is_error else ("unconfigured" if unconfigured else "ok")
            disp_label = data.get("_display_label")
            updates.append((svc_id, bar_lbl, mb_lbl, state, details, svc, disp_label))

        self._pending.put(updates)


# ─── Entry ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    TokemonApp().run()
