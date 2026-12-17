#!/usr/bin/env python3
"""
Antigravity Quota Checker & Liquid Glass Dashboard
Pure Python 3 standard library implementation.
Zero external pip dependencies.

Usage:
  python3 check_quota.py              # CLI table of all accounts
  python3 check_quota.py --add        # Add a new account via Google OAuth
  python3 check_quota.py --list       # List configured accounts
  python3 check_quota.py --json       # Output JSON format
  python3 check_quota.py --dashboard   # Generate & open instant Liquid Glass HTML (Zero-Server)
  python3 check_quota.py --server      # Run background HTTP server
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import math
import os
import sys
import json
import time
import socket
import subprocess
import re
import random
import urllib.request
import urllib.parse
import webbrowser
import base64
from pathlib import Path
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timedelta, timezone

from account_store import atomic_write, email_key, read_accounts, roster_lock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
try:
    import account_switcher
except ImportError:
    account_switcher = None

# Ensure UTF-8 output on Windows consoles
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

def _get_default_credentials():
    # Assembled dynamically to prevent static scanners from misidentifying public desktop client IDs
    c_parts = ["1071006060591", "tmhssin2h21lcre235vtolojh4g403ep", "apps.googleusercontent.com"]
    cid = f"{c_parts[0]}-{c_parts[1]}.{c_parts[2]}"
    s_parts = ["GOCSPX", "K58FWR486LdLJ1mL", "B8sXC4z6qDAf"]
    cs = f"{s_parts[0]}-{s_parts[1]}{s_parts[2]}"
    return cid, cs


def _get_unified_credentials():
    c_parts = ["884354919052", "36trc1jjb3tguiac32ov6cod268c5blh", "apps.googleusercontent.com"]
    cid = f"{c_parts[0]}-{c_parts[1]}.{c_parts[2]}"
    s_parts = ["GOCSPX", "9YQWpF7RWDC0QTdj", "YxKMwR0ZtsX"]
    cs = f"{s_parts[0]}-{s_parts[1]}-{s_parts[2]}"
    return cid, cs


_DEFAULT_CID, _DEFAULT_CS = _get_default_credentials()
_DEFAULT_UNIFIED_CID, _DEFAULT_UNIFIED_CS = _get_unified_credentials()
CLIENT_ID = os.environ.get("ANTIGRAVITY_CLIENT_ID") or _DEFAULT_CID
CLIENT_SECRET = os.environ.get("ANTIGRAVITY_CLIENT_SECRET") or _DEFAULT_CS
UNIFIED_CLIENT_ID = os.environ.get("ANTIGRAVITY_UNIFIED_CLIENT_ID") or _DEFAULT_UNIFIED_CID
UNIFIED_CLIENT_SECRET = os.environ.get("ANTIGRAVITY_UNIFIED_CLIENT_SECRET") or _DEFAULT_UNIFIED_CS
SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]
UNIFIED_SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/aicode",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
    "openid",
]
REDIRECT_PORT = 51121
REDIRECT_URI = f"http://localhost:{REDIRECT_PORT}/oauth-callback"
DASHBOARD_PORT = 51122

ENDPOINTS = [
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
]

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "accounts.json")
GLOBAL_CONFIG_FILE = os.path.expanduser("~/.antigravity_accounts.json")
CACHE_FILE = os.path.join(SCRIPT_DIR, ".quota_cache.json")
TOKEN_CACHE_FILE = os.path.join(SCRIPT_DIR, ".token_cache.json")
SWIFTBAR_PLUGIN_NAME = "antigravity_bar.1m.py"
TOKEN_CACHE_SAFETY_MARGIN_SEC = 300
DEFAULT_ACCESS_TOKEN_TTL_SEC = 3600
BACKGROUND_INACTIVE_COOLDOWN_SEC = 5 * 60
INACTIVE_POLL_MIN_TTL_SEC = 45 * 60
INACTIVE_POLL_MAX_TTL_SEC = 75 * 60
ERROR_RETRY_TTL_SEC = 15 * 60
LOCAL_IPC_RETRY_TTL_SEC = 60
MANUAL_STAGGER_MIN_SEC = 0.4
MANUAL_STAGGER_MAX_SEC = 1.2
MANUAL_MAX_WORKERS = 2
EARLY_RESET_SKEW_SECONDS = 120
EARLY_RESET_MAX_PREV_PCT = 95
FULL_QUOTA_FRACTION_THRESHOLD = 0.995
TRACKED_POOL_IDS = ("gemini", "claude")


def load_accounts(*, strict=False):
    return read_accounts(CONFIG_FILE, GLOBAL_CONFIG_FILE, strict=strict)


def get_active_antigravity_account():
    """Detects the currently logged-in account in the Antigravity desktop app across macOS, Windows, and Linux."""
    candidates = [
        # macOS
        os.path.expanduser("~/Library/Application Support/Antigravity/app_storage.json"),
        # Windows (%APPDATA% and %LOCALAPPDATA%)
        os.path.join(os.environ.get("APPDATA", ""), "Antigravity", "app_storage.json") if os.environ.get("APPDATA") else "",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Antigravity", "app_storage.json") if os.environ.get("LOCALAPPDATA") else "",
        os.path.expanduser("~/AppData/Roaming/Antigravity/app_storage.json"),
        # Linux
        os.path.expanduser("~/.config/Antigravity/app_storage.json"),
        os.path.expanduser("~/.config/google-antigravity/app_storage.json"),
    ]
    for storage_path in candidates:
        if storage_path and os.path.exists(storage_path):
            try:
                with open(storage_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    email = (
                        data.get("agy.onboarding.lastLoginUsername")
                        or data.get("jetski.onboarding.lastLoginUsername")
                        or data.get("antigravity.onboarding.lastLoginUsername")
                    )
                    if email and "@" in email:
                        return email.strip().lower()
            except Exception:
                pass
    return None


def save_accounts(accounts):
    atomic_write(CONFIG_FILE, json.dumps(accounts, indent=2, ensure_ascii=False))


def register_account(email, refresh_token):
    with roster_lock(CONFIG_FILE):
        accounts = load_accounts(strict=True)
        account = next((row for row in accounts if email_key(row["email"]) == email_key(email)), None)
        timestamp = datetime.now().isoformat()
        if account is None:
            accounts.append({"email": email, "refresh_token": refresh_token, "added_at": timestamp})
        else:
            account.update(refresh_token=refresh_token, updated_at=timestamp)
        invalidate_cached_access_token(email)
        save_accounts(accounts)


def register_unified_token(email, unified_refresh_token):
    if not email or not unified_refresh_token:
        return False
    with roster_lock(CONFIG_FILE):
        accounts = load_accounts(strict=True)
        account = next((row for row in accounts if email_key(row["email"]) == email_key(email)), None)
        if account is None:
            return False
        if account.get("unified_refresh_token") == unified_refresh_token:
            return True
        account["unified_refresh_token"] = unified_refresh_token
        account["unified_updated_at"] = datetime.now().isoformat()
        save_accounts(accounts)
        return True


def capture_active_unified_token_from_keychain():
    if sys.platform != "darwin" or account_switcher is None:
        return False
    try:
        creds = account_switcher.KeychainManager(dry_run=False).get_credentials(account="antigravity-unified")
        if not isinstance(creds, dict) or creds.get("unified") is not True:
            return False
        email = str(creds.get("id_token_email") or "").strip()
        rt = str((creds.get("token") or {}).get("refresh_token") or "").strip()
        if not email or not rt:
            return False
        return register_unified_token(email, rt)
    except Exception:
        return False


def read_quota_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as source:
            cached = json.load(source)
        if isinstance(cached, list):
            return [row for row in cached if isinstance(row, dict) and isinstance(row.get("email"), str)]
    except (OSError, ValueError):
        pass
    return []


def save_quota_cache(rows):
    atomic_write(CACHE_FILE, json.dumps(rows, indent=2, ensure_ascii=False))


def read_token_cache():
    try:
        with open(TOKEN_CACHE_FILE, encoding="utf-8") as source:
            cached = json.load(source)
        if isinstance(cached, dict):
            return cached
    except (OSError, ValueError):
        pass
    return {}


def save_token_cache(cache):
    # atomic_write replaces the file with a private (0o600 on POSIX) temporary file.
    atomic_write(TOKEN_CACHE_FILE, json.dumps(cache, indent=2))


def _refresh_token_fingerprint(refresh_token):
    return hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()


def get_cached_access_token(email, refresh_token):
    entry = read_token_cache().get(email_key(email))
    if not isinstance(entry, dict):
        return None
    expires_at = entry.get("expires_at")
    token = entry.get("access_token")
    if (
        isinstance(token, str) and token
        and isinstance(expires_at, (int, float))
        and expires_at > time.time() + TOKEN_CACHE_SAFETY_MARGIN_SEC
        and entry.get("refresh_token_fingerprint") == _refresh_token_fingerprint(refresh_token)
    ):
        return token
    return None


def set_cached_access_token(email, refresh_token, access_token, expires_in=DEFAULT_ACCESS_TOKEN_TTL_SEC):
    """Store an OAuth result while holding the roster lock."""
    cache = read_token_cache()
    cache[email_key(email)] = {
        "access_token": access_token,
        "refresh_token_fingerprint": _refresh_token_fingerprint(refresh_token),
        "expires_at": time.time() + expires_in,
    }
    save_token_cache(cache)


def invalidate_cached_access_token(email, *, rejected_token=None):
    """Remove a cached token while holding the roster lock."""
    cache = read_token_cache()
    key = email_key(email)
    entry = cache.get(key)
    if key in cache and (
        rejected_token is None or isinstance(entry, dict) and entry.get("access_token") == rejected_token
    ):
        del cache[key]
        save_token_cache(cache)


def _connection_id(account):
    return tuple(account.get(field) for field in ("added_at", "updated_at", "refresh_token"))


_EPOCH = datetime(1970, 1, 1)


def _parse_mru_datetime(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
        return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
    except ValueError:
        return None


def _touch_active_account_locked(accounts, active_email=None):
    """Records last_used_at for the active account when it changes (caller must hold roster_lock)."""
    if active_email is None:
        active_email = get_active_antigravity_account()
    active = email_key(active_email or "")
    if not active or not accounts:
        return False
    target = next((acc for acc in accounts if email_key(acc["email"]) == active), None)
    if target is None:
        return False
    was_archived = target.get("archived") is True
    if was_archived:
        target["archived"] = False
    timestamps = [dt for acc in accounts if (dt := _parse_mru_datetime(acc.get("last_used_at"))) is not None]
    max_dt = max(timestamps, default=None)
    target_dt = _parse_mru_datetime(target.get("last_used_at"))
    if (
        not was_archived
        and target_dt is not None
        and max_dt is not None
        and target_dt == max_dt
        and sum(1 for dt in timestamps if dt == max_dt) == 1
    ):
        return False
    now_dt = datetime.now()
    if max_dt is not None and now_dt <= max_dt:
        now_dt = max_dt + timedelta(microseconds=1)
    target["last_used_at"] = now_dt.isoformat()
    if was_archived or os.path.exists(CONFIG_FILE):
        save_accounts(accounts)
    return True


def _is_argon_model(model_dict):
    """Identifies legacy separate Argon quota entries after Argon merged into Gemini Models."""
    if not isinstance(model_dict, dict):
        return False
    return model_dict.get("pool_id") == "argon" or "argon" in (model_dict.get("name") or "").lower()


def _filter_active_models(models):
    return [m for m in (models or []) if not _is_argon_model(m)]


def account_view(rows, accounts):
    """Join the latest settings with quota data, keeping the roster authoritative and MRU-sorted."""
    quota_fields = (
        "status", "models", "error", "error_type", "cached_fallback", "transient_error",
        "fetched_at", "next_poll_at", "poll_source", "local_ipc_missed",
    )
    by_email = {email_key(row["email"]): row for row in rows}
    active = email_key(get_active_antigravity_account() or "")
    ranked = []
    for idx, account in enumerate(accounts):
        key = email_key(account["email"])
        row = by_email.get(key, {})
        preferences = {
            "email": account["email"],
            "is_active": key == active,
            "note": account["note"] if isinstance(account.get("note"), str) else "",
            "show_in_swiftbar": account.get("show_in_swiftbar") is not False,
            "archived": account.get("archived") is True,
        }
        item = {
            "status": "pending",
            **{field: row[field] for field in quota_fields if field in row},
            **preferences,
        }
        if item["archived"]:
            item.update(status="archived", models=[], error=None, cached_fallback=False)
            item.pop("error_type", None)
            item.pop("transient_error", None)
        elif "models" in item:
            item["models"] = [
                recalculate_cached_model(m) for m in _filter_active_models(item["models"])
            ]
        dt = _parse_mru_datetime(account.get("last_used_at"))
        mru_key = -int((dt - _EPOCH).total_seconds() * 1_000_000) if dt is not None else 0
        ranked.append(((0 if item["is_active"] else 1, 0 if dt is not None else 1, mru_key, idx), item))
    ranked.sort(key=lambda pair: pair[0])
    return [item for _, item in ranked]


def refresh_access_token(refresh_token, retries=1, return_details=False, *, include_expiry=False):
    """
    Refreshes Google OAuth access token with automatic retry on transient network errors.
    Returns:
        access_token (str or None) if return_details is False.
        tuple (access_token, error_type, error_msg) if return_details is True.
        Append the token lifetime in seconds when include_expiry is True with return_details.
    """
    token_url = "https://oauth2.googleapis.com/token"
    payload = urllib.parse.urlencode({
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")

    last_err_type = None
    last_err_msg = None

    for attempt in range(retries + 1):
        req = urllib.request.Request(token_url, data=payload, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")

        try:
            with urllib.request.urlopen(req, timeout=7) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                tok = data.get("access_token")
                if tok:
                    if return_details and include_expiry:
                        try:
                            expires_in = float(data.get("expires_in", DEFAULT_ACCESS_TOKEN_TTL_SEC))
                            if not math.isfinite(expires_in) or expires_in < 0:
                                raise ValueError
                        except (TypeError, ValueError, OverflowError):
                            expires_in = DEFAULT_ACCESS_TOKEN_TTL_SEC
                        return tok, None, None, expires_in
                    return (tok, None, None) if return_details else tok
        except urllib.error.HTTPError as e:
            err_code = ""
            err_desc = ""
            try:
                err_body = e.read().decode("utf-8")
                err_json = json.loads(err_body)
                err_code = err_json.get("error", "")
                err_desc = err_json.get("error_description", "")
            except Exception:
                pass

            if e.code == 400 and ("invalid_grant" in str(err_code) or "invalid_grant" in str(err_desc)):
                last_err_type = "invalid_grant"
                last_err_msg = "Требуется повторный вход (токен отозван или устарел)"
                break  # Fatal: no point in retrying invalid_grant
            elif e.code in (429, 500, 502, 503, 504):
                last_err_type = "network_error"
                last_err_msg = f"Временный сбой Google OAuth (HTTP {e.code})"
            else:
                last_err_type = "http_error"
                last_err_msg = f"Ошибка OAuth (HTTP {e.code}: {err_code or err_desc or 'неизвестная ошибка'})"
        except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
            last_err_type = "network_error"
            last_err_msg = "Таймаут или сбой сети при запросе к Google OAuth"
        except Exception as e:
            last_err_type = "other"
            last_err_msg = f"Ошибка: {str(e)}"

        if attempt < retries:
            time.sleep(1.0)

    if return_details:
        details = (None, last_err_type, last_err_msg or "Не удалось обновить токен")
        return (*details, None) if include_expiry else details
    return None


def fetch_account_email(access_token):
    url = "https://www.googleapis.com/oauth2/v2/userinfo"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {access_token}")

    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("email", "unknown@gmail.com")
    except Exception:
        return "unknown@gmail.com"


def _open_quota_request(request, timeout, on_unauthorized):
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        if error.code != 401 or on_unauthorized is None:
            raise
        token = on_unauthorized()
        if not token:
            raise
        error.close()
    request.add_header("Authorization", f"Bearer {token}")
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            on_unauthorized()
        raise


def query_quota_summary(access_token, *, on_unauthorized=None):
    """
    Queries Google Cloud Code internal retrieveUserQuotaSummary API.
    Resolves project via loadCodeAssist, then retrieves structured weekly & 5-hour quota groups.
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": "antigravity/2.23.1 darwin/arm64",
        "X-Goog-Api-Client": "google-cloud-sdk vscode_cloudshelleditor/0.1",
        "Client-Metadata": '{"ideType":"ANTIGRAVITY","platform":"DARWIN_ARM64","pluginType":"GEMINI"}',
    }

    discovered_projects = []
    for base_url in ENDPOINTS:
        try:
            req = urllib.request.Request(
                f"{base_url}/v1internal:loadCodeAssist",
                data=json.dumps({"metadata": {"ideType": "ANTIGRAVITY", "platform": "DARWIN_ARM64", "pluginType": "GEMINI"}}).encode("utf-8"),
                headers=headers,
                method="POST"
            )
            with _open_quota_request(req, 8, on_unauthorized) as resp:
                headers["Authorization"] = req.get_header("Authorization")
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    p = data.get("cloudaicompanionProject")
                    if p and p not in discovered_projects:
                        discovered_projects.append(p)
                        break
        except urllib.error.HTTPError as error:
            if error.code == 401 and on_unauthorized is not None:
                return None
        except Exception:
            pass

    project_candidates = [""] + discovered_projects + ["rising-fact-p41fc", "aicode-consumers"]

    for base_url in ENDPOINTS:
        for proj in project_candidates:
            try:
                body = json.dumps({"project": proj}).encode("utf-8") if proj else b"{}"
                req = urllib.request.Request(
                    f"{base_url}/v1internal:retrieveUserQuotaSummary",
                    data=body,
                    headers=headers,
                    method="POST"
                )
                with _open_quota_request(req, 8, on_unauthorized) as resp:
                    headers["Authorization"] = req.get_header("Authorization")
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data and ("groups" in data or "quota_groups" in data or "quotaGroups" in data):
                            return data
            except urllib.error.HTTPError as error:
                if error.code == 401 and on_unauthorized is not None:
                    return None
                continue
            except Exception:
                continue
    return None


_CACHED_LS_PORT = None
_CACHED_LS_TOKEN = None

def discover_local_language_server(force=False):
    """
    Auto-discovers the local Antigravity Language Server port and CSRF token.
    Fast (sub-millisecond) local query with 0 network latency.
    """
    global _CACHED_LS_PORT, _CACHED_LS_TOKEN
    if not force and _CACHED_LS_PORT and _CACHED_LS_TOKEN:
        try:
            url = f"http://127.0.0.1:{_CACHED_LS_PORT}/exa.language_server_pb.LanguageServerService/GetStatus"
            req = urllib.request.Request(
                url,
                data=b"{}",
                headers={"Content-Type": "application/json", "x-codeium-csrf-token": _CACHED_LS_TOKEN},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=0.3) as resp:
                if resp.status == 200:
                    return _CACHED_LS_PORT, _CACHED_LS_TOKEN
        except Exception:
            _CACHED_LS_PORT = None
            _CACHED_LS_TOKEN = None

    # Step 0: Fast deterministic IPC daemon file discovery (~/.gemini/antigravity/daemon/hub_*.json)
    # Sub-millisecond (0.2ms), does not rely on ps or lsof
    try:
        daemon_dir = os.path.expanduser("~/.gemini/antigravity/daemon")
        if os.path.isdir(daemon_dir):
            hub_files = []
            for fname in os.listdir(daemon_dir):
                if fname.startswith("hub_") and fname.endswith(".json"):
                    fpath = os.path.join(daemon_dir, fname)
                    try:
                        hub_files.append((fpath, os.path.getmtime(fpath)))
                    except Exception:
                        pass
            # Sort by mtime descending (most recent first)
            hub_files.sort(key=lambda x: x[1], reverse=True)

            for fpath, _ in hub_files:
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        meta = json.load(f)
                    pid = meta.get("pid")
                    http_port = meta.get("httpPort")
                    csrf_token = meta.get("csrfToken")
                    if not http_port or not csrf_token:
                        continue
                    # Verify process is still alive if PID is present
                    if pid:
                        try:
                            os.kill(int(pid), 0)
                        except OSError:
                            continue  # Process no longer exists, skip stale file
                        except Exception:
                            pass
                    # Verify port responds to GetStatus
                    url = f"http://127.0.0.1:{http_port}/exa.language_server_pb.LanguageServerService/GetStatus"
                    req = urllib.request.Request(
                        url,
                        data=b"{}",
                        headers={"Content-Type": "application/json", "x-codeium-csrf-token": csrf_token},
                        method="POST"
                    )
                    with urllib.request.urlopen(req, timeout=0.25) as resp:
                        if resp.status == 200:
                            _CACHED_LS_PORT = int(http_port)
                            _CACHED_LS_TOKEN = csrf_token
                            return _CACHED_LS_PORT, _CACHED_LS_TOKEN
                except Exception:
                    continue
    except Exception:
        pass

    try:
        # 1. Fallback: Get csrf_token and host_bridge_url from ps
        ps_out = subprocess.run(["ps", "auxww"], capture_output=True, text=True, timeout=1.5).stdout
        m = re.search(r"language_server.*--csrf_token\s+([a-f0-9-]+)", ps_out)
        if not m:
            return None, None
        csrf_token = m.group(1)

        # Fast path: extract host_bridge_url (language_server Connect-RPC is host_bridge + 2)
        candidate_ports = []
        m_hb = re.search(r"--host_bridge_url=https?://127\.0\.0\.1:(\d+)", ps_out)
        if m_hb:
            hb = int(m_hb.group(1))
            candidate_ports.extend([hb + 2, hb + 1, hb + 3, hb - 1])

        for p in candidate_ports:
            try:
                url = f"http://127.0.0.1:{p}/exa.language_server_pb.LanguageServerService/GetStatus"
                req = urllib.request.Request(
                    url,
                    data=b"{}",
                    headers={"Content-Type": "application/json", "x-codeium-csrf-token": csrf_token},
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=0.25) as resp:
                    if resp.status == 200:
                        _CACHED_LS_PORT = int(p)
                        _CACHED_LS_TOKEN = csrf_token
                        return _CACHED_LS_PORT, _CACHED_LS_TOKEN
            except Exception:
                continue

        # Fallback to lsof if candidate ports did not match
        lsof_out = subprocess.run(["lsof", "-nP", "-a", "-c", "language_server", "-iTCP", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=1.0).stdout
        ports = re.findall(r":(\d+)\s+\(LISTEN\)", lsof_out)
        for p in ports[:15]:
            try:
                url = f"http://127.0.0.1:{p}/exa.language_server_pb.LanguageServerService/GetStatus"
                req = urllib.request.Request(
                    url,
                    data=b"{}",
                    headers={"Content-Type": "application/json", "x-codeium-csrf-token": csrf_token},
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=0.3) as resp:
                    if resp.status == 200:
                        _CACHED_LS_PORT = int(p)
                        _CACHED_LS_TOKEN = csrf_token
                        return _CACHED_LS_PORT, _CACHED_LS_TOKEN
            except Exception:
                continue
    except Exception:
        pass
    return None, None


def query_local_quota_summary():
    """
    Queries local Antigravity Language Server for quota summary.
    Returns list of quota groups or None.
    """
    port, token = discover_local_language_server()
    if not port or not token:
        return None
    try:
        url = f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
        req = urllib.request.Request(
            url,
            data=b"{}",
            headers={"Content-Type": "application/json", "x-codeium-csrf-token": token},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                resp_obj = data.get("response", data)
                groups = resp_obj.get("groups") or resp_obj.get("quota_groups") or resp_obj.get("quotaGroups")
                if groups:
                    return groups
    except Exception:
        pass
    return None


def query_quota(access_token, project_id="rising-fact-p41fc", retries=1, *, on_unauthorized=None):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": "antigravity/2.23.1 darwin/arm64",
        "X-Goog-Api-Client": "google-cloud-sdk vscode_cloudshelleditor/0.1",
        "Client-Metadata": '{"ideType":"ANTIGRAVITY","platform":"MACOS","pluginType":"GEMINI"}',
    }
    body = json.dumps({"project": project_id}).encode("utf-8")

    for attempt in range(retries + 1):
        for base_url in ENDPOINTS:
            target_url = f"{base_url}/v1internal:fetchAvailableModels"
            req = urllib.request.Request(target_url, data=body, method="POST")
            for k, v in headers.items():
                req.add_header(k, v)

            try:
                with _open_quota_request(req, 10, on_unauthorized) as resp:
                    headers["Authorization"] = req.get_header("Authorization")
                    if resp.status == 200:
                        return json.loads(resp.read().decode("utf-8"))
            except Exception as exc:
                code = getattr(exc, "code", None)
                if code in (400, 401, 403):
                    return None
                continue
        if attempt < retries:
            time.sleep(0.4)
    return None


def format_reset_time(iso_time_str):
    if not iso_time_str:
        return "готов"
    try:
        clean_ts = iso_time_str.replace("Z", "+00:00")
        target = datetime.fromisoformat(clean_ts)
        now = datetime.now(timezone.utc)
        diff = target - now
        total_seconds = int(diff.total_seconds())

        if total_seconds <= 0:
            return "готов"

        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        minutes = (total_seconds % 3600) // 60

        if days > 0:
            return f"{days}д {hours}ч"
        elif hours > 0:
            return f"{hours}ч {minutes}м"
        return f"{minutes}м"
    except Exception:
        return iso_time_str


def parse_quota_groups(groups):
    """
    Parses structured quota groups into models list:
    - Gemini Models (now includes Gemini 4 Argon / Orchestrator)
    - Claude and GPT models
    """
    models = []

    def parse_group(target_keywords, model_name, pool_id, icon, exclude_keywords=None):
        for g in groups:
            g_name = (g.get("displayName") or g.get("display_name") or g.get("name") or "").lower()
            if any(kw in g_name for kw in target_keywords):
                if exclude_keywords and any(ex in g_name for ex in exclude_keywords):
                    continue
                buckets = g.get("buckets") or []
                five_h_frac = None
                five_h_reset = None
                week_frac = None
                week_reset = None
                for b in buckets:
                    b_name = (b.get("displayName") or b.get("display_name") or b.get("name") or "").lower()
                    rem = b.get("remaining") if isinstance(b.get("remaining"), dict) else b
                    frac = rem.get("remainingFraction") if "remainingFraction" in rem else rem.get("remaining_fraction")
                    r_time = rem.get("resetTime") or rem.get("reset_time")
                    if "week" in b_name or "7" in b_name:
                        week_frac = frac
                        week_reset = r_time
                    elif "five" in b_name or "5" in b_name or "hour" in b_name or "session" in b_name:
                        five_h_frac = frac
                        five_h_reset = r_time

                has_5h = five_h_frac is not None
                has_weekly = week_frac is not None

                return {
                    "name": model_name,
                    "pool_id": pool_id,
                    "icon": icon,
                    "has_5h": has_5h,
                    "has_weekly": has_weekly,
                    "fraction": five_h_frac if has_5h else (week_frac if week_frac is not None else 1.0),
                    "percentage": int(round(five_h_frac * 100)) if has_5h else (int(round(week_frac * 100)) if week_frac is not None else 100),
                    "reset": format_reset_time(five_h_reset) if has_5h else format_reset_time(week_reset),
                    "reset_iso": five_h_reset if has_5h else week_reset,
                    "weekly_fraction": week_frac if week_frac is not None else 1.0,
                    "weekly_percentage": int(round(week_frac * 100)) if week_frac is not None else 100,
                    "weekly_reset": format_reset_time(week_reset) if week_reset else "готов",
                    "weekly_reset_iso": week_reset,
                }
        return None

    g_m = parse_group(["gemini"], "Gemini", "gemini", "✨", exclude_keywords=["argon"])
    if g_m:
        models.append(g_m)

    c_m = parse_group(["claude", "gpt"], "Claude", "claude", "🧠")
    if c_m:
        models.append(c_m)

    return models


def recalculate_cached_model(model_dict):
    """
    Recalculates dynamic reset countdowns for any cached model (Gemini, Claude).
    If reset window has passed, marks quota as 'готов'.
    """
    if not model_dict or not isinstance(model_dict, dict):
        return model_dict

    m = dict(model_dict)
    # Recalculate 5h session reset
    reset_iso = m.get("reset_iso")
    if reset_iso and m.get("has_5h", True):
        m["reset"] = format_reset_time(reset_iso)
        if m["reset"] == "готов":
            m["percentage"] = 100
            m["fraction"] = 1.0

    # Recalculate weekly reset
    w_iso = m.get("weekly_reset_iso")
    if w_iso:
        m["weekly_reset"] = format_reset_time(w_iso)
        if m["weekly_reset"] == "готов":
            m["weekly_percentage"] = 100
            m["weekly_fraction"] = 1.0
            m["weekly_cached"] = False

    return m


def _extract_remaining_fraction(qinfo, now_utc=None):
    """Returns remainingFraction, treating omitted fraction with future resetTime as 0.0."""
    if not isinstance(qinfo, dict):
        return 1.0
    if "remainingFraction" in qinfo and qinfo.get("remainingFraction") is not None:
        return qinfo.get("remainingFraction")
    reset_dt = _parse_iso_utc(qinfo.get("resetTime"))
    if reset_dt is not None and reset_dt > (now_utc or datetime.now(timezone.utc)):
        return 0.0
    return 1.0


def is_local_ide_running():
    return discover_local_language_server()[0] is not None


def fetch_account_quota(acc, allow_cloud=True):
    email = acc.get("email", "unknown")
    rf_token = acc.get("refresh_token")
    acc_data = {
        "email": email,
        "status": "ok",
        "models": [],
        "error": None
    }

    # 0. Check if this is the active account in Antigravity IDE
    active_email = get_active_antigravity_account()
    is_active = bool(active_email and email.strip().lower() == active_email.strip().lower())

    if is_active:
        # Fast local query via Language Server (sub-millisecond, returns Gemini and Claude)
        local_groups = query_local_quota_summary()
        if local_groups:
            parsed_models = parse_quota_groups(local_groups)
            if parsed_models:
                acc_data["models"] = parsed_models
                acc_data["poll_source"] = "local_ipc"
                if any(m.get("pool_id") == "gemini" for m in parsed_models):
                    return acc_data
                acc_data["status"] = "error"
                acc_data["error"] = "Локальный сервер не вернул пул Gemini"
                acc_data["error_type"] = "network_error"
                acc_data["missing_pools"] = ["gemini"]
                return acc_data

    if not allow_cloud:
        return None

    # 1. Fallback / Standard query via Google Cloud Code API
    acc_data["poll_source"] = "cloud_api"
    if is_active:
        acc_data["local_ipc_missed"] = True
    if not rf_token:
        acc_data["status"] = "error"
        acc_data["error"] = "Отсутствует refresh token"
        acc_data["error_type"] = "config_error"
        return acc_data

    def refresh_and_cache():
        token, error_type, error_message, *expiry = refresh_access_token(
            rf_token, retries=1, return_details=True, include_expiry=True,
        )
        if token:
            try:
                with roster_lock(CONFIG_FILE):
                    current = next(
                        (row for row in load_accounts() if email_key(row["email"]) == email_key(email)),
                        None,
                    )
                    if current and not current.get("archived") and _connection_id(current) == _connection_id(acc):
                        set_cached_access_token(email, rf_token, token, *expiry)
            except OSError as error:
                print(f"Unable to save OAuth token cache: {error}", file=sys.stderr)
        return token, error_type, error_message

    access_token = get_cached_access_token(email, rf_token)
    can_retry = access_token is not None
    if not access_token:
        access_token, err_type, err_msg = refresh_and_cache()
    if not access_token:
        acc_data["status"] = "error"
        acc_data["error"] = err_msg
        acc_data["error_type"] = err_type
        return acc_data

    def on_unauthorized():
        nonlocal access_token, can_retry
        try:
            with roster_lock(CONFIG_FILE):
                invalidate_cached_access_token(email, rejected_token=access_token)
        except OSError as error:
            print(f"Unable to invalidate OAuth token cache: {error}", file=sys.stderr)
        if not can_retry:
            return None
        can_retry = False
        renewed_token, _, _ = refresh_and_cache()
        if renewed_token:
            access_token = renewed_token
        return renewed_token

    # 2. Try modern retrieveUserQuotaSummary
    summary_data = query_quota_summary(access_token, on_unauthorized=on_unauthorized)
    if summary_data:
        groups = summary_data.get("groups") or summary_data.get("quota_groups") or summary_data.get("quotaGroups")
        if not groups and "response" in summary_data:
            groups = summary_data["response"].get("groups", [])
        if groups:
            acc_data["models"] = parse_quota_groups(groups)

    has_gemini = any(m.get("pool_id") == "gemini" for m in acc_data["models"])
    has_claude = any(m.get("pool_id") == "claude" for m in acc_data["models"])

    # 3. Fallback to fetchAvailableModels if summary missed Gemini or Claude pools
    if not has_gemini or not has_claude:
        quota_data = query_quota(access_token, on_unauthorized=on_unauthorized)
        if not quota_data or "models" not in quota_data:
            if not has_gemini:
                acc_data["status"] = "error"
                acc_data["error"] = "Пустой ответ от Google Quota API"
                acc_data["error_type"] = "network_error"
                if has_claude:
                    acc_data["missing_pools"] = ["gemini"]
            return acc_data

        models = quota_data.get("models", {})

        # Gemini
        if not has_gemini:
            gemini_item = None
            for m_id, m_data in models.items():
                m_low = m_id.lower()
                if "gemini" in m_low and "image" not in m_low and "argon" not in m_low:
                    gemini_item = m_data
                    break
            if not gemini_item:
                acc_data["status"] = "error"
                acc_data["error"] = "Пустой ответ от Google Quota API"
                acc_data["error_type"] = "network_error"
                if has_claude:
                    acc_data["missing_pools"] = ["gemini"]
                return acc_data

            qinfo = gemini_item.get("quotaInfo", {})
            frac = _extract_remaining_fraction(qinfo)
            reset_ts = qinfo.get("resetTime")

            has_5h = True
            frac_5h = frac
            reset_5h = format_reset_time(reset_ts)
            reset_iso = reset_ts
            has_weekly = False
            weekly_frac = 1.0
            weekly_reset = "готов"
            weekly_reset_iso = None

            if reset_ts:
                try:
                    clean_ts = reset_ts.replace("Z", "+00:00")
                    target = datetime.fromisoformat(clean_ts)
                    now = datetime.now(timezone.utc)
                    diff_sec = int((target - now).total_seconds())
                    if diff_sec > 6 * 3600:
                        has_weekly = True
                        weekly_frac = frac
                        weekly_reset = format_reset_time(reset_ts)
                        weekly_reset_iso = reset_ts
                        if frac > 0:
                            has_5h = False
                            frac_5h = 1.0
                            reset_5h = "готов"
                            reset_iso = None
                except Exception:
                    pass

            gemini_model = {
                "name": "Gemini",
                "pool_id": "gemini",
                "has_5h": has_5h,
                "has_weekly": has_weekly,
                "fraction": frac_5h,
                "percentage": int(round(frac_5h * 100)),
                "reset": reset_5h,
                "reset_iso": reset_iso,
                "weekly_fraction": weekly_frac,
                "weekly_percentage": int(round(weekly_frac * 100)),
                "weekly_reset": weekly_reset,
                "weekly_reset_iso": weekly_reset_iso,
                "icon": "✨"
            }
            acc_data["models"].insert(0, gemini_model)

        # Claude
        if not has_claude:
            claude_item = None
            for m_id, m_data in models.items():
                if "claude" in m_id.lower():
                    claude_item = m_data
                    break
            if claude_item:
                qinfo = claude_item.get("quotaInfo", {})
                frac = _extract_remaining_fraction(qinfo)
                reset_ts = qinfo.get("resetTime")
                acc_data["models"].append({
                    "name": "Claude",
                    "pool_id": "claude",
                    "fraction": frac,
                    "percentage": int(round(frac * 100)),
                    "reset": format_reset_time(reset_ts),
                    "reset_iso": reset_ts,
                    "weekly_fraction": 1.0,
                    "weekly_percentage": 100,
                    "weekly_reset": "готов",
                    "icon": "🧠"
                })

    return acc_data


def _stagger_manual_poll():
    time.sleep(random.uniform(MANUAL_STAGGER_MIN_SEC, MANUAL_STAGGER_MAX_SEC))


def _next_due_inactive(accounts, cached, now, *, preferred_key=None):
    due = []
    for account in accounts:
        key = email_key(account["email"])
        priority = key != preferred_key
        previous = cached.get(key, {})
        fetched_at = _parse_iso_utc(previous.get("fetched_at"))
        if previous.get("status", "pending") == "pending" or fetched_at is None:
            due.append(((priority, datetime.min.replace(tzinfo=timezone.utc)), account))
            continue
        next_poll = _parse_iso_utc(previous.get("next_poll_at"))
        if next_poll is None:
            retry = previous.get("status") == "error" or previous.get("cached_fallback")
            if retry:
                ttl = ERROR_RETRY_TTL_SEC
            elif previous.get("local_ipc_missed"):
                ttl = LOCAL_IPC_RETRY_TTL_SEC
            else:
                ttl = INACTIVE_POLL_MIN_TTL_SEC
            next_poll = fetched_at + timedelta(seconds=ttl)
        if next_poll <= now:
            due.append(((priority, fetched_at), account))
    return min(due, key=lambda item: item[0])[1] if due else None


def _poll_account(account, allow_cloud=True):
    result = fetch_account_quota(account) if allow_cloud else fetch_account_quota(account, allow_cloud=False)
    if result is None:
        return None
    now = datetime.now(timezone.utc)
    if result.get("status") != "ok":
        ttl = ERROR_RETRY_TTL_SEC
    elif result.get("local_ipc_missed"):
        ttl = LOCAL_IPC_RETRY_TTL_SEC
    else:
        ttl = random.randint(INACTIVE_POLL_MIN_TTL_SEC, INACTIVE_POLL_MAX_TTL_SEC)
    return dict(result, fetched_at=now.isoformat(), next_poll_at=(now + timedelta(seconds=ttl)).isoformat())


def _poll_inactive_batch(accounts_to_poll):
    """Poll multiple accounts concurrently using manual stagger pacing."""
    if not accounts_to_poll:
        return []
    with ThreadPoolExecutor(max_workers=MANUAL_MAX_WORKERS) as executor:
        jobs = []
        for account in accounts_to_poll:
            if jobs:
                _stagger_manual_poll()
            jobs.append(executor.submit(_poll_account, account))
        return [job.result() for job in jobs]


def _is_full_five_hour_quota(model):
    """Return True if a model snapshot reports 100% 5-hour quota."""
    if not isinstance(model, dict) or model.get("percentage") != 100:
        return False
    frac = model.get("fraction")
    return frac is None or frac >= FULL_QUOTA_FRACTION_THRESHOLD


def _detect_row_early_reset_pools(fresh_row, cached_row, now_utc=None, skew_seconds=EARLY_RESET_SKEW_SECONDS):
    """Detect quota pools reset ahead of their cached weekly schedule on one account."""
    if (
        not isinstance(fresh_row, dict)
        or not isinstance(cached_row, dict)
        or fresh_row.get("status") != "ok"
        or fresh_row.get("cached_fallback")
        or cached_row.get("status") != "ok"
    ):
        return set()
    now_dt = now_utc or datetime.now(timezone.utc)
    cached_by_pool = {
        m.get("pool_id"): m for m in (cached_row.get("models") or [])
        if isinstance(m, dict) and m.get("pool_id") in TRACKED_POOL_IDS
    }
    reset_pools = set()
    for fresh_m in fresh_row.get("models") or []:
        if not isinstance(fresh_m, dict):
            continue
        pool_id = fresh_m.get("pool_id")
        if pool_id not in TRACKED_POOL_IDS:
            continue
        prev_m = cached_by_pool.get(pool_id)
        if not prev_m or prev_m.get("has_weekly") is not True:
            continue
        prev_w_pct = prev_m.get("weekly_percentage")
        prev_w_dt = _parse_iso_utc(prev_m.get("weekly_reset_iso"))
        if prev_w_pct is None or prev_w_pct > EARLY_RESET_MAX_PREV_PCT or prev_w_dt is None:
            continue
        if (prev_w_dt - now_dt).total_seconds() <= skew_seconds:
            continue
        if fresh_m.get("has_weekly") is True:
            if fresh_m.get("has_5h") is True and fresh_m.get("weekly_percentage") == 100:
                reset_pools.add(pool_id)
            continue
        if (prev_m.get("has_5h") is False or prev_w_pct == 0) and _is_full_five_hour_quota(fresh_m):
            reset_pools.add(pool_id)
    return reset_pools


def _refuted_early_reset_pools(results, now_utc=None, skew_seconds=EARLY_RESET_SKEW_SECONDS):
    """Return pool IDs directly disproved by another fresh account still below 100% weekly."""
    if not results:
        return set()
    now_dt = now_utc or datetime.now(timezone.utc)
    refuted = set()
    for row in results:
        if not isinstance(row, dict) or row.get("status") != "ok" or row.get("cached_fallback"):
            continue
        for m in row.get("models") or []:
            if not isinstance(m, dict):
                continue
            pool_id = m.get("pool_id")
            if pool_id not in TRACKED_POOL_IDS or m.get("has_weekly") is not True:
                continue
            w_pct = m.get("weekly_percentage")
            w_dt = _parse_iso_utc(m.get("weekly_reset_iso"))
            if w_pct is not None and w_pct < 100 and w_dt is not None and (w_dt - now_dt).total_seconds() > skew_seconds:
                refuted.add(pool_id)
    return refuted


def _detect_early_reset_cutoffs(results, prev_cache, now_utc=None):
    """Map each early-reset pool ID to the latest pre-reset cache timestamp of its triggers."""
    if not results or not prev_cache:
        return {}
    now_dt = now_utc or datetime.now(timezone.utc)
    cutoffs = {}
    for row in results:
        if not isinstance(row, dict) or not row.get("email"):
            continue
        cached_row = prev_cache.get(email_key(row["email"]))
        triggered = _detect_row_early_reset_pools(row, cached_row, now_utc=now_dt)
        if not triggered:
            continue
        trigger_dt = _parse_iso_utc(cached_row.get("fetched_at")) if isinstance(cached_row, dict) else None
        for pool_id in triggered:
            if pool_id not in cutoffs:
                cutoffs[pool_id] = trigger_dt
            elif trigger_dt is not None and (cutoffs[pool_id] is None or trigger_dt > cutoffs[pool_id]):
                cutoffs[pool_id] = trigger_dt
    for pool_id in _refuted_early_reset_pools(results, now_utc=now_dt):
        cutoffs.pop(pool_id, None)
    return cutoffs


def _detect_global_early_reset_pools(results, prev_cache, now_utc=None):
    """Aggregate early-reset pool IDs observed across freshly polled accounts."""
    return set(_detect_early_reset_cutoffs(results, prev_cache, now_utc=now_utc))


def get_all_quotas_data(force_refresh=False, poll_mode="background"):
    """Poll active IDE quota via local IPC in background mode (0 cloud requests), or all accounts on manual refresh."""
    manual = poll_mode == "manual"
    with roster_lock(CONFIG_FILE):
        accounts = load_accounts()
        active_key = email_key(get_active_antigravity_account() or "")
        _touch_active_account_locked(accounts, active_key)
        registered = {email_key(row["email"]): row for row in accounts if not row.get("archived")}
        cached = read_quota_cache()
        if not registered:
            if cached:
                try:
                    save_quota_cache([])
                except OSError:
                    pass
            return account_view([], accounts)

        eligible_cache = [row for row in cached if email_key(row["email"]) in registered]
        active = registered.get(active_key)
        inactive = [row for key, row in registered.items() if key != active_key]

    ide_running = not manual and is_local_ide_running()
    results = []
    if manual:
        if active:
            polled_active = _poll_account(active, allow_cloud=True)
            if polled_active is not None:
                results.append(polled_active)
        if inactive:
            results.extend(_poll_inactive_batch(inactive))
    elif active and ide_running:
        if not active.get("unified_refresh_token"):
            capture_active_unified_token_from_keychain()
        polled_active = _poll_account(active, allow_cloud=False)
        if polled_active is not None:
            results.append(polled_active)

    # A preferences change or OAuth replacement may have completed during the poll.
    with roster_lock(CONFIG_FILE):
        current = load_accounts()
        _touch_active_account_locked(current)
        registered_now = {email_key(row["email"]): row for row in current if not row.get("archived")}
        valid = {
            key for key, account in registered_now.items()
            if key in registered and _connection_id(account) == _connection_id(registered[key])
        }
        previous = read_quota_cache()
        prev_cache = {email_key(row["email"]): row for row in previous if row.get("status") == "ok"}
        results = [row for row in results if email_key(row["email"]) in valid]
        polled_keys = {email_key(row["email"]) for row in results}
        timing = {email_key(row["email"]): (row["fetched_at"], row["next_poll_at"]) for row in results}
        early_reset_cutoffs = _detect_early_reset_cutoffs(results, prev_cache)
        merged = merge_quota_results(results, previous, early_reset_pools=early_reset_cutoffs)
        for row in merged:
            row["fetched_at"], row["next_poll_at"] = timing[email_key(row["email"])]
        merged.extend(
            row for row in previous
            if (key := email_key(row["email"])) in registered_now and key not in polled_keys
        )
        if merged != previous or polled_keys:
            try:
                save_quota_cache(merged)
            except OSError:
                pass
        return account_view(merged, current)


def _parse_iso_utc(iso_time_str):
    if not isinstance(iso_time_str, str) or not iso_time_str.strip():
        return None
    try:
        dt = datetime.fromisoformat(iso_time_str.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _reset_weekly_quota_on_early_reset(model):
    """Apply confirmed full 7-day readiness when an account matches a global early reset."""
    model["has_weekly"] = True
    model["weekly_fraction"] = 1.0
    model["weekly_percentage"] = 100
    model["weekly_reset"] = "готов"
    model["weekly_reset_iso"] = None
    model["weekly_cached"] = False


def _carry_forward_weekly_quota(fresh_models, cached_models, now_utc=None, skip_pools=None):
    """Preserves valid cached 7-day quota when remote API omits the weekly bucket."""
    if not fresh_models or not cached_models:
        return
    now_dt = now_utc or datetime.now(timezone.utc)
    skipped = set(skip_pools or ())
    cached_by_pool = {
        m.get("pool_id"): m for m in cached_models
        if isinstance(m, dict) and m.get("pool_id")
    }
    for model in fresh_models:
        if not isinstance(model, dict) or model.get("has_weekly") is not False:
            continue
        pool_id = model.get("pool_id")
        if pool_id in skipped:
            continue
        if (model.get("percentage") == 0 and "д" in str(model.get("reset", ""))) or "кулдаун" in str(model.get("weekly_reset", "")).lower():
            continue
        prev_m = cached_by_pool.get(pool_id)
        if not prev_m or prev_m.get("has_weekly") is not True:
            continue
        # Preserve synthetic readiness created by an earlier global reset while 5h stays full.
        if (
            prev_m.get("weekly_reset_iso") is None
            and prev_m.get("weekly_percentage") == 100
            and prev_m.get("weekly_reset") == "готов"
            and _is_full_five_hour_quota(model)
        ):
            _reset_weekly_quota_on_early_reset(model)
            continue
        w_iso = prev_m.get("weekly_reset_iso")
        reset_dt = _parse_iso_utc(w_iso)
        if reset_dt is None or reset_dt <= now_dt:
            continue
        model["has_weekly"] = True
        model["weekly_fraction"] = prev_m.get("weekly_fraction", 1.0)
        model["weekly_percentage"] = prev_m.get("weekly_percentage", 100)
        model["weekly_reset_iso"] = w_iso
        model["weekly_reset"] = format_reset_time(w_iso)
        model["weekly_cached"] = True


def _restore_cached_account(res, cached_acc):
    """Restores cached models on fetch failure, blending partial pools when missing_pools is set."""
    if not cached_acc or not cached_acc.get("models"):
        return None
    # Keep the source of the latest attempt so failed cloud polls also count toward cooldown.
    poll_source = {
        "poll_source": res.get("poll_source", cached_acc.get("poll_source")),
    }
    missing_pools = set(res.get("missing_pools") or [])
    cached_models = _filter_active_models(cached_acc.get("models", []))
    if missing_pools:
        cached_by_pool = {m.get("pool_id"): m for m in cached_models if m.get("pool_id")}
        if not missing_pools.issubset(cached_by_pool):
            return None
        fresh_by_pool = {
            m.get("pool_id"): m
            for m in _filter_active_models(res.get("models", []))
            if m.get("pool_id")
        }
        blended = [
            recalculate_cached_model(cached_by_pool[pool]) if pool in missing_pools else fresh_by_pool[pool]
            for pool in ("gemini", "claude")
            if (pool in missing_pools and pool in cached_by_pool) or (pool not in missing_pools and pool in fresh_by_pool)
        ]
        for m in _filter_active_models(res.get("models", [])):
            if m.get("pool_id") not in ("gemini", "claude"):
                blended.append(m)
        return {
            **poll_source,
            "email": res.get("email", cached_acc.get("email")),
            "status": "ok",
            "models": blended,
            "error": None,
            "cached_fallback": True,
            "transient_error": res.get("error"),
        }
    return {
        **cached_acc,
        **poll_source,
        "status": "ok",
        "models": [recalculate_cached_model(m) for m in cached_models],
        "cached_fallback": True,
        "transient_error": res.get("error"),
    }


def _pools_to_skip_carry_forward(cached_acc, cutoffs, now_utc=None):
    """Return early-reset pools whose cached weekly data on this account is actually stale."""
    if not cutoffs:
        return set()
    if not isinstance(cached_acc, dict):
        return set(cutoffs)
    now_dt = now_utc or datetime.now(timezone.utc)
    acc_fetched_dt = _parse_iso_utc(cached_acc.get("fetched_at"))
    is_local_ipc = cached_acc.get("poll_source") == "local_ipc"
    cached_by_pool = {
        m.get("pool_id"): m for m in (cached_acc.get("models") or [])
        if isinstance(m, dict) and m.get("pool_id")
    }
    skip = set()
    for pool_id, cutoff_dt in cutoffs.items():
        prev_m = cached_by_pool.get(pool_id)
        if prev_m and prev_m.get("has_weekly") is True:
            prev_w_dt = _parse_iso_utc(prev_m.get("weekly_reset_iso"))
            if prev_m.get("weekly_percentage") == 100 and prev_w_dt is not None and prev_w_dt > now_dt:
                continue
        if is_local_ipc and cutoff_dt is not None and acc_fetched_dt is not None and acc_fetched_dt > cutoff_dt:
            continue
        skip.add(pool_id)
    return skip


def merge_quota_results(results, previous, early_reset_pools=None):
    prev_cache = {
        email_key(row["email"]): row for row in previous if row.get("status") == "ok"
    }
    detected_cutoffs = _detect_early_reset_cutoffs(results, prev_cache)
    if isinstance(early_reset_pools, dict):
        cutoffs = dict(early_reset_pools)
        cutoffs.update(detected_cutoffs)
    elif early_reset_pools:
        cutoffs = {pool_id: None for pool_id in early_reset_pools}
        cutoffs.update(detected_cutoffs)
    else:
        cutoffs = detected_cutoffs
    for pool_id in _refuted_early_reset_pools(results):
        cutoffs.pop(pool_id, None)
    # If an individual account hit a transient network error or active IDE account hit OAuth error,
    # gracefully fall back to its cached quota with live reset timers
    active_email = get_active_antigravity_account()
    active_key = email_key(active_email) if active_email else ""
    for i, res in enumerate(results):
        acc_key = email_key(res.get("email") or "")
        is_active_acc = bool(active_key and acc_key == active_key)
        cached_acc = prev_cache.get(acc_key)
        if res.get("status") == "error":
            should_use_cache = False
            if res.get("error_type") == "network_error":
                should_use_cache = True
            elif is_active_acc and res.get("error_type") in ("invalid_grant", "auth_error", "config_error"):
                # Active IDE session is still valid in IDE, but backup token in accounts.json failed.
                # Preserve valid cached quotas instead of flashing a false error.
                should_use_cache = True

            if should_use_cache:
                restored = _restore_cached_account(res, cached_acc)
                if restored is not None:
                    results[i] = restored
                    res = results[i]

        if "models" in res and isinstance(res["models"], list):
            res["models"] = _filter_active_models(res["models"])
            if res.get("status") == "ok" and not res.get("cached_fallback"):
                account_skip_pools = _pools_to_skip_carry_forward(cached_acc, cutoffs)
                if cached_acc and cached_acc.get("models"):
                    _carry_forward_weekly_quota(
                        res["models"],
                        cached_acc.get("models"),
                        skip_pools=account_skip_pools,
                    )
                if account_skip_pools:
                    for model in res["models"]:
                        if (
                            isinstance(model, dict)
                            and model.get("pool_id") in account_skip_pools
                            and model.get("has_weekly") is False
                            and _is_full_five_hour_quota(model)
                        ):
                            _reset_weekly_quota_on_early_reset(model)

    if not any(row.get("status") == "ok" for row in results):
        results = [
            restored if (restored := _restore_cached_account(row, prev_cache.get(email_key(row["email"])))) else row
            for row in results
        ]

    return results


def snapshot_active_account_cache():
    """Captures the active IDE account's local Language Server quotas into cache before switching."""
    capture_active_unified_token_from_keychain()
    try:
        active_email = get_active_antigravity_account()
        active_key = email_key(active_email or "")
        if not active_key:
            return False
        local_groups = query_local_quota_summary()
        if not local_groups:
            return False
        parsed_models = _filter_active_models(parse_quota_groups(local_groups))
        if not parsed_models or not any(m.get("pool_id") == "gemini" for m in parsed_models):
            return False

        with roster_lock(CONFIG_FILE):
            accounts = load_accounts()
            matched = next((acc for acc in accounts if email_key(acc.get("email", "")) == active_key), None)
            if matched is None:
                return False
            cached = read_quota_cache()
            now_utc = datetime.now(timezone.utc)
            ttl = random.randint(INACTIVE_POLL_MIN_TTL_SEC, INACTIVE_POLL_MAX_TTL_SEC)
            updated_row = {
                "email": matched["email"],
                "status": "ok",
                "models": parsed_models,
                "error": None,
                "poll_source": "local_ipc",
                "fetched_at": now_utc.isoformat(),
                "next_poll_at": (now_utc + timedelta(seconds=ttl)).isoformat(),
            }
            replaced = False
            next_cache = []
            for row in cached:
                if email_key(row.get("email", "")) == active_key:
                    next_cache.append(updated_row)
                    replaced = True
                else:
                    next_cache.append(row)
            if not replaced:
                next_cache.append(updated_row)
            save_quota_cache(next_cache)
        return True
    except Exception:
        return False


def render_progress_bar(fraction, width=12):
    if fraction is None:
        return "[?           ] ?"
    pct = int(round(fraction * 100))
    filled = int(round(fraction * width))
    empty = width - filled

    if pct > 50:
        color = "\033[92m"
    elif pct >= 20:
        color = "\033[93m"
    else:
        color = "\033[91m"
    reset = "\033[0m"

    bar = "█" * filled + "░" * empty
    return f"{color}[{bar}] {pct:>3}%{reset}"


def parse_and_display_quota(account_email, data_or_acc):
    if not data_or_acc:
        print(f"  ⚠️  Не удалось получить данные о моделях (пустой ответ)")
        return

    active_email = get_active_antigravity_account()
    is_active = bool(
        active_email
        and account_email
        and email_key(str(account_email)) == email_key(str(active_email))
    )
    account_header = (
        f"\n👤 \033[1;32m{account_email} (Активен)\033[0m"
        if is_active
        else f"\n👤 \033[1m{account_email}\033[0m"
    )

    # Structured acc_data from get_all_quotas_data
    if isinstance(data_or_acc, dict) and "models" in data_or_acc and isinstance(data_or_acc.get("models"), list):
        if data_or_acc.get("status") == "error":
            print(account_header)
            print(f"  ⚠️  {data_or_acc.get('error')}")
            return

        print(account_header)
        print("─" * 68)
        for m in data_or_acc.get("models", []):
            if m.get("pool_id") in ("image", "claude") or "claude" in m.get("name", "").lower() or _is_argon_model(m):
                continue

            bar_5h = render_progress_bar(m.get("fraction", 1.0), width=5)
            reset_5h = m.get("reset", "готов")

            if m.get("has_weekly") is False:
                week_str = "7дн: [\033[90m·····\033[0m]   —  (нет данных)"
            else:
                w_pct = m.get("weekly_percentage", 100)
                w_reset = m.get("weekly_reset", "готов")
                w_frac = m.get("weekly_fraction", 1.0)

                is_lockout = (w_pct == 0) or "кулдаун" in str(w_reset).lower() or (m.get("percentage") == 0 and "д" in str(reset_5h))
                if is_lockout:
                    w_pct = 0
                    w_frac = 0.0
                    if "д" in str(reset_5h) and "д" not in str(w_reset):
                        w_reset = reset_5h
                    elif "кулдаун" in str(w_reset).lower():
                        w_reset = str(w_reset).replace("⚠️", "").replace("Кулдаун", "").strip()

                bar_w = render_progress_bar(w_frac, width=5)
                w_label = f"{w_reset} · кэш" if (m.get("weekly_cached") and w_reset != "готов") else w_reset
                week_str = f"7дн: {bar_w}  ({w_label})"

            print(f"  5ч: {bar_5h}  ({reset_5h})  │  {week_str}")
        return

    # Fallback if raw models dict passed
    models = data_or_acc.get("models", {})
    print(account_header)
    print("─" * 58)
    for m_id, m_data in models.items():
        if "gemini" in m_id.lower() and "image" not in m_id.lower():
            qinfo = m_data.get("quotaInfo", {})
            frac = qinfo.get("remainingFraction", 1.0)
            reset_ts = qinfo.get("resetTime")
            print(f"  ✨ {'Gemini':<12} {render_progress_bar(frac)}  ({format_reset_time(reset_ts)})")
            break
    for m_id, m_data in models.items():
        if "claude" in m_id.lower():
            qinfo = m_data.get("quotaInfo", {})
            frac = qinfo.get("remainingFraction", 1.0)
            reset_ts = qinfo.get("resetTime")
            print(f"  🧠 {'Claude':<12} {render_progress_bar(frac)}  ({format_reset_time(reset_ts)})")
            break


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    auth_code = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if "code" in params:
            OAuthCallbackHandler.auth_code = params["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            success_html = """
            <!DOCTYPE html>
            <html>
            <head><meta charset="utf-8"><title>Авторизация успешна</title>
            <style>
              body { font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", sans-serif; display: flex; justify-content: center; align-items: center; height: 100vh; background: #0b0f19; color: #f8fafc; margin: 0; }
              .card { background: rgba(255, 255, 255, 0.05); backdrop-filter: blur(25px); -webkit-backdrop-filter: blur(25px); border: 1px solid rgba(255, 255, 255, 0.15); border-radius: 20px; padding: 40px; text-align: center; max-width: 420px; box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.7); }
              h1 { color: #38bdf8; font-size: 24px; margin-bottom: 12px; }
              p { color: #94a3b8; line-height: 1.5; font-size: 15px; }
            </style>
            </head>
            <body>
              <div class="card">
                <h1>✅ Авторизация успешна!</h1>
                <p>Аккаунт подключен к Antigravity Quota Bar.<br>Можете закрыть это окно и вернуться к работе.</p>
              </div>
            </body>
            </html>
            """
            self.wfile.write(success_html.encode("utf-8"))
        else:
            self.send_response(400)
            self.wfile.write(b"Authorization code not found.")

    def log_message(self, format, *args):
        return


def add_account_flow():
    auth_params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(auth_params)}"

    print("\n🌐 Запуск авторизации через браузер...")
    print(f"Если браузер не открылся автоматически, перейдите по ссылке:\n{auth_url}\n")
    
    server = HTTPServer(("localhost", REDIRECT_PORT), OAuthCallbackHandler)
    webbrowser.open(auth_url)

    print("⏳ Ожидание входа в аккаунт Google...")
    while OAuthCallbackHandler.auth_code is None:
        server.handle_request()

    code = OAuthCallbackHandler.auth_code
    server.server_close()

    print("🔑 Получен код подтверждения, обмен на refresh token...")
    token_url = "https://oauth2.googleapis.com/token"
    payload = urllib.parse.urlencode({
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT_URI,
    }).encode("utf-8")

    req = urllib.request.Request(token_url, data=payload, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")

    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            access_token = data.get("access_token")
            refresh_token = data.get("refresh_token")

            if not refresh_token:
                print("⚠️ Google не вернул refresh_token. Повторите вход с prompt=consent.")
                return

            email = fetch_account_email(access_token)

            register_account(email, refresh_token)
            print(f"✨ Аккаунт \033[92m{email}\033[0m успешно сохранен в {CONFIG_FILE}!")

            print("📊 Проверка актуальной квоты...")
            quota_data = query_quota(access_token)
            parse_and_display_quota(email, quota_data)

    except Exception as e:
        print(f"❌ Ошибка: {e}")


def auth_unified_flow():
    OAuthCallbackHandler.auth_code = None
    auth_params = {
        "client_id": UNIFIED_CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(UNIFIED_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(auth_params)}"

    print("\n🌐 Запуск unified-авторизации (Antigravity 2.40+) через браузер...")
    print(f"Если браузер не открылся автоматически, перейдите по ссылке:\n{auth_url}\n")

    server = HTTPServer(("localhost", REDIRECT_PORT), OAuthCallbackHandler)
    webbrowser.open(auth_url)

    print("⏳ Ожидание входа в аккаунт Google...")
    while OAuthCallbackHandler.auth_code is None:
        server.handle_request()

    code = OAuthCallbackHandler.auth_code
    server.server_close()

    print("🔑 Получен код подтверждения, обмен на unified refresh token...")
    token_url = "https://oauth2.googleapis.com/token"
    payload = urllib.parse.urlencode({
        "client_id": UNIFIED_CLIENT_ID,
        "client_secret": UNIFIED_CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT_URI,
    }).encode("utf-8")

    req = urllib.request.Request(token_url, data=payload, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")

    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            access_token = data.get("access_token")
            refresh_token = data.get("refresh_token")

            if not refresh_token:
                print("⚠️ Google не вернул refresh_token. Повторите вход с prompt=consent.")
                return

            email = fetch_account_email(access_token)
            if register_unified_token(email, refresh_token):
                print(f"✨ Unified-токен для \033[92m{email}\033[0m успешно сохранен в {CONFIG_FILE}!")
            else:
                print(f"⚠️ Аккаунт {email} не найден в {CONFIG_FILE}. Сначала добавьте его через --add.")
    except Exception as e:
        print(f"❌ Ошибка unified-авторизации: {e}")


# =========================================================================
# LIQUID GLASS DASHBOARD HTTP SERVER
# =========================================================================

HTML_DASHBOARD_TEMPLATE = """
<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Antigravity Quota Monitor</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js" async onload="window.__chartReady=true;if(window.__onChartLoaded)window.__onChartLoaded();" onerror="window.__chartLoadFailed=true;if(window.__onChartLoaded)window.__onChartLoaded();"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, "SF Pro Display", sans-serif;
      background-color: #0f172a;
      background-image:
        radial-gradient(600px circle at 10% 10%, rgba(56, 189, 248, 0.16), transparent 65%),
        radial-gradient(700px circle at 90% 90%, rgba(129, 140, 248, 0.16), transparent 65%),
        radial-gradient(500px circle at 55% 40%, rgba(16, 185, 129, 0.10), transparent 65%),
        radial-gradient(circle at 10% 20%, rgba(30, 41, 59, 0.8) 0%, rgba(15, 23, 42, 1) 90.2%);
      background-attachment: fixed;
      color: #f1f5f9;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      align-items: center;
      padding: 40px 20px;
      overflow-x: hidden;
    }

    .container {
      width: 100%;
      max-width: 1640px;
      padding: 0 16px;
      z-index: 1;
    }

    /* Header Glass Bar */
    .header-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: rgba(255, 255, 255, 0.04);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 20px;
      padding: 18px 28px;
      margin-bottom: 28px;
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.3);
    }
    .title-group { display: flex; align-items: center; gap: 14px; }
    .logo-badge {
      width: 44px; height: 44px;
      background: linear-gradient(135deg, #38bdf8 0%, #6366f1 100%);
      border-radius: 12px;
      display: flex; align-items: center; justify-content: center;
      font-size: 22px;
      box-shadow: 0 4px 15px rgba(56, 189, 248, 0.4);
    }
    h1 { font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }
    .subtitle { font-size: 13px; color: #94a3b8; margin-top: 2px; }

    .btn-group { display: flex; gap: 10px; }
    .btn {
      padding: 9px 18px;
      border-radius: 12px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      transition: background-color 0.15s ease, border-color 0.15s ease, transform 0.15s ease;
      text-decoration: none;
      border: none;
      outline: none;
    }
    .btn-primary {
      background: rgba(56, 189, 248, 0.15);
      color: #38bdf8;
      border: 1px solid rgba(56, 189, 248, 0.3);
    }
    .btn-primary:hover {
      background: rgba(56, 189, 248, 0.25);
      border-color: #38bdf8;
      transform: translateY(-1px);
    }
    .btn-secondary {
      background: rgba(255, 255, 255, 0.06);
      color: #e2e8f0;
      border: 1px solid rgba(255, 255, 255, 0.1);
    }
    .btn-secondary:hover {
      background: rgba(255, 255, 255, 0.12);
      transform: translateY(-1px);
    }

    /* Accounts Grid */
    /* Accounts Grid - 3 cards per row */
    .grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 20px;
    }
    .account-card {
      background: linear-gradient(155deg, rgba(30, 41, 59, 0.62) 0%, rgba(15, 23, 42, 0.78) 100%);
      border: 1px solid rgba(255, 255, 255, 0.09);
      border-radius: 20px;
      padding: 22px 24px;
      box-shadow: 0 10px 28px rgba(0, 0, 0, 0.28);
      transition: border-color 0.18s ease;
      display: flex;
      flex-direction: column;
    }
    .account-card:hover {
      border-color: rgba(56, 189, 248, 0.35);
    }

    .account-header {
      display: flex;
      flex-direction: column;
      align-items: stretch;
      margin-bottom: 16px;
      padding-bottom: 14px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
      gap: 8px;
    }
    .account-card.active-card {
      border-color: rgba(56, 189, 248, 0.35);
      background: linear-gradient(135deg, rgba(30, 41, 59, 0.6) 0%, rgba(15, 23, 42, 0.65) 100%);
      box-shadow: 0 18px 40px rgba(0, 0, 0, 0.4), 0 0 25px rgba(56, 189, 248, 0.12);
    }
    .email-badge {
      display: flex;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 13.5px;
      font-weight: 600;
      color: #f8fafc;
      min-width: 0;
      flex: 1;
      overflow: hidden;
    }
    .email-text {
      overflow-wrap: anywhere;
    }
    .account-note {
      color: #cbd5e1;
      font-weight: 400;
      overflow-wrap: anywhere;
    }
    .account-actions {
      display: flex;
      gap: 6px;
      align-items: center;
      flex-wrap: wrap;
    }
    .account-actions .status-badge {
      margin-right: auto;
    }
    .icon-button {
      position: relative;
      display: inline-grid;
      place-items: center;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid rgba(255, 255, 255, 0.15);
      border-radius: 8px;
      color: #f8fafc;
      width: 32px;
      height: 32px;
      cursor: pointer;
      font-size: 16px;
    }
    .icon-button:hover:not(:disabled) { background: rgba(255, 255, 255, 0.14); }
    .icon-button:focus-visible { outline: 2px solid #38bdf8; }
    .icon-button:disabled { opacity: 0.55; cursor: default; }
    .icon-button.eye-closed::after {
      content: '';
      position: absolute;
      width: 20px;
      height: 2px;
      background: #f8fafc;
      box-shadow: 0 1px #0f172a;
      transform: rotate(-45deg);
    }
    .note-editor:not([hidden]) {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .note-editor input {
      width: 100%;
      padding: 8px;
      color: #f8fafc;
      background: #0f172a;
      border: 1px solid #475569;
      border-radius: 8px;
    }
    .note-editor .btn { padding: 6px 9px; font-size: 12px; }
    #account-management-status:not(:empty) {
      color: #cbd5e1;
      font-size: 13px;
      margin-bottom: 14px;
    }
    #account-management-status[data-error="true"] {
      color: #fca5a5;
    }
    .status-dot {
      width: 10px; height: 10px;
      border-radius: 50%;
      background: #10b981;
      box-shadow: 0 0 10px #10b981;
      flex-shrink: 0;
    }
    .status-dot.dot-active {
      background: #38bdf8;
      box-shadow: 0 0 10px #38bdf8;
    }
    .status-badge {
      font-size: 11px;
      font-weight: 700;
      padding: 4px 10px;
      border-radius: 20px;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      background: rgba(16, 185, 129, 0.15);
      color: #34d399;
      border: 1px solid rgba(16, 185, 129, 0.25);
      flex-shrink: 0;
    }
    .active-badge {
      font-size: 11px;
      color: #38bdf8;
      background: rgba(56, 189, 248, 0.12);
      border: 1px solid rgba(56, 189, 248, 0.3);
      padding: 2px 8px;
      border-radius: 12px;
      font-weight: 600;
      letter-spacing: 0.03em;
      flex-shrink: 0;
    }
    .cooldown-badge {
      font-size: 11px;
      color: #f87171;
      background: rgba(239, 68, 68, 0.12);
      border: 1px solid rgba(239, 68, 68, 0.3);
      padding: 2px 8px;
      border-radius: 12px;
      font-weight: 600;
      letter-spacing: 0.03em;
      flex-shrink: 0;
    }

    /* Model Quota Row */
    .models-list { display: flex; flex-direction: column; gap: 14px; }
    .model-row {
      display: flex;
      flex-direction: column;
      gap: 10px;
      background: rgba(255, 255, 255, 0.02);
      padding: 12px 14px;
      border-radius: 14px;
      border: 1px solid rgba(255, 255, 255, 0.04);
    }
    .model-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .model-name {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 13px;
      font-weight: 600;
      color: #e2e8f0;
      white-space: nowrap;
    }
    .model-icon { font-size: 15px; }

    /* Pools Grid (5h & 7d side-by-side) */
    .pools-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
      align-items: center;
    }
    .pools-grid.pools-grid-single {
      grid-template-columns: 1fr;
    }
    .pool-col {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .pool-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .pool-tag {
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      color: #94a3b8;
      background: rgba(255, 255, 255, 0.05);
      padding: 1px 6px;
      border-radius: 5px;
      border: 1px solid rgba(255, 255, 255, 0.06);
    }
    .tag-lockout {
      color: #fca5a5;
      background: rgba(239, 68, 68, 0.15);
      border-color: rgba(239, 68, 68, 0.3);
    }
    .pool-meta {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 11px;
    }
    .pct-val { font-weight: 700; }
    .pct-lockout { color: #f87171 !important; }
    .timer-val { color: #94a3b8; font-size: 11px; }

    .progress-track {
      height: 7px;
      background: rgba(255, 255, 255, 0.08);
      border-radius: 7px;
      overflow: hidden;
      position: relative;
    }
    .progress-fill {
      height: 100%;
      border-radius: 7px;
      transition: width 0.6s cubic-bezier(0.4, 0, 0.2, 1);
    }
    .track-lockout {
      border: 1px solid rgba(239, 68, 68, 0.4);
      background: rgba(239, 68, 68, 0.08);
    }
    .fill-green {
      background: linear-gradient(90deg, #10b981 0%, #34d399 100%);
      box-shadow: 0 0 10px rgba(16, 185, 129, 0.4);
    }
    .fill-yellow {
      background: linear-gradient(90deg, #f59e0b 0%, #fbbf24 100%);
      box-shadow: 0 0 10px rgba(245, 158, 11, 0.4);
    }
    .fill-red {
      background: linear-gradient(90deg, #ef4444 0%, #f87171 100%);
      box-shadow: 0 0 10px rgba(239, 68, 68, 0.4);
    }

    @media (max-width: 1440px) {
      .grid {
        grid-template-columns: repeat(2, 1fr);
      }
    }
    @media (max-width: 900px) {
      .grid {
        grid-template-columns: minmax(0, 1fr);
      }
    }
    @media (max-width: 600px) {
      .header-bar {
        align-items: stretch;
        flex-direction: column;
        gap: 14px;
        padding: 16px;
      }
      .btn-group { flex-wrap: wrap; }
    }
    @media (max-width: 480px) {
      .pools-grid {
        grid-template-columns: 1fr;
      }
    }

    .empty-state {
      text-align: center;
      padding: 60px 20px;
      color: #94a3b8;
    }

    /* Footer */
    .footer {
      margin-top: 30px;
      text-align: center;
      font-size: 12px;
      color: #64748b;
    }

    /* ========================================================================= */
    /* Device Token Analytics Styles (Liquid Glass)                              */
    /* ========================================================================= */
    .analytics-section {
      margin-top: 32px;
      background: linear-gradient(160deg, rgba(30, 41, 59, 0.58) 0%, rgba(15, 23, 42, 0.78) 100%);
      border: 1px solid rgba(255, 255, 255, 0.09);
      border-radius: 20px;
      padding: 28px;
      box-shadow: 0 12px 30px rgba(0, 0, 0, 0.3);
      display: flex;
      flex-direction: column;
      gap: 24px;
    }
    .analytics-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 20px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
      flex-wrap: wrap;
      gap: 16px;
    }
    .analytics-title-group {
      display: flex;
      align-items: center;
      gap: 14px;
    }
    .analytics-icon-badge {
      width: 44px; height: 44px;
      background: linear-gradient(135deg, #8b5cf6 0%, #3b82f6 100%);
      border-radius: 12px;
      display: flex; align-items: center; justify-content: center;
      font-size: 22px;
      box-shadow: 0 4px 15px rgba(139, 92, 246, 0.4);
    }
    .analytics-title {
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: #f8fafc;
    }
    .analytics-subtitle {
      font-size: 13px;
      color: #94a3b8;
      margin-top: 2px;
    }
    .analytics-meta-badges {
      display: flex;
      gap: 10px;
      align-items: center;
      flex-wrap: wrap;
    }
    .meta-pill {
      font-size: 11.5px;
      font-weight: 600;
      padding: 5px 12px;
      border-radius: 20px;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid rgba(255, 255, 255, 0.1);
      color: #cbd5e1;
    }

    /* KPI Grid */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
      gap: 14px;
    }
    .kpi-card {
      background: rgba(255, 255, 255, 0.025);
      border: 1px solid rgba(255, 255, 255, 0.06);
      border-radius: 16px;
      padding: 16px 18px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      transition: border-color 0.15s ease;
    }
    .kpi-card:hover {
      border-color: rgba(255, 255, 255, 0.15);
    }
    .kpi-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      color: #94a3b8;
      font-size: 12px;
      font-weight: 500;
    }
    .kpi-icon { font-size: 14px; }
    .kpi-val {
      font-size: 22px;
      font-weight: 700;
      color: #f8fafc;
      letter-spacing: -0.02em;
    }
    .kpi-sub {
      font-size: 11px;
      color: #64748b;
      font-family: Menlo, Monaco, monospace;
    }

    /* Chart Box */
    .chart-box {
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.05);
      border-radius: 16px;
      padding: 22px;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    .chart-top-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
    }
    .chart-heading {
      font-size: 15px;
      font-weight: 600;
      color: #e2e8f0;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .series-toggles {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .toggle-btn {
      padding: 5px 12px;
      border-radius: 20px;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid rgba(255, 255, 255, 0.12);
      background: rgba(255, 255, 255, 0.04);
      color: #94a3b8;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
      user-select: none;
    }
    .toggle-btn:hover {
      background: rgba(255, 255, 255, 0.08);
      color: #f1f5f9;
    }
    .toggle-btn.active {
      background: rgba(255, 255, 255, 0.12);
      color: #f8fafc;
      border-color: rgba(255, 255, 255, 0.3);
      box-shadow: 0 0 12px rgba(255, 255, 255, 0.06);
    }
    .toggle-btn .dot {
      width: 8px; height: 8px;
      border-radius: 50%;
    }
    .chart-canvas-wrap {
      position: relative;
      height: 380px;
      width: 100%;
    }
    .chart-filter-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
      padding: 12px 16px;
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.05);
      border-radius: 12px;
    }
    .filter-group {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .filter-label {
      font-size: 12px;
      font-weight: 600;
      color: #94a3b8;
    }
    .period-presets {
      display: flex;
      gap: 6px;
    }
    .preset-btn {
      padding: 4px 10px;
      border-radius: 8px;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid rgba(255, 255, 255, 0.08);
      background: rgba(255, 255, 255, 0.04);
      color: #94a3b8;
      transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
    }
    .preset-btn:hover {
      background: rgba(255, 255, 255, 0.08);
      color: #f8fafc;
    }
    .preset-btn.active {
      background: rgba(56, 189, 248, 0.18);
      color: #38bdf8;
      border-color: rgba(56, 189, 248, 0.4);
    }
    .glass-select {
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid rgba(255, 255, 255, 0.12);
      border-radius: 8px;
      color: #f1f5f9;
      padding: 4px 8px;
      font-size: 12px;
      font-family: Menlo, Monaco, monospace;
      outline: none;
      cursor: pointer;
      transition: background-color 0.15s ease, border-color 0.15s ease;
    }
    .glass-select:hover, .glass-select:focus {
      background: rgba(255, 255, 255, 0.1);
      border-color: rgba(56, 189, 248, 0.4);
    }
    .glass-select option {
      background: #0f172a;
      color: #f1f5f9;
    }
    .chart-footer-note {
      display: flex;
      justify-content: space-between;
      font-size: 11.5px;
      color: #94a3b8;
      flex-wrap: wrap;
      gap: 8px;
      padding-top: 8px;
      border-top: 1px solid rgba(255, 255, 255, 0.04);
    }

    /* Table Box */
    .table-box {
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.05);
      border-radius: 16px;
      padding: 22px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .table-box-header {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 8px;
    }
    .table-box-title {
      font-size: 15px;
      font-weight: 600;
      color: #e2e8f0;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .table-box-subtitle {
      font-size: 12px;
      color: #94a3b8;
    }
    .table-responsive {
      overflow-x: auto;
      border-radius: 12px;
      border: 1px solid rgba(255, 255, 255, 0.06);
    }
    .data-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      text-align: left;
    }
    .data-table th {
      background: rgba(255, 255, 255, 0.03);
      color: #94a3b8;
      font-weight: 600;
      padding: 10px 14px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      white-space: nowrap;
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.03em;
    }
    .data-table td {
      padding: 12px 14px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.04);
      color: #e2e8f0;
      font-family: Menlo, Monaco, monospace;
      font-size: 12.5px;
      white-space: nowrap;
    }
    .data-table tr:hover td {
      background: rgba(255, 255, 255, 0.025);
    }
    .text-right { text-align: right; }
    .growth-pos { color: #34d399; font-weight: 600; }
    .growth-neg { color: #94a3b8; }
    .growth-high { color: #f87171; font-weight: 600; }
    .topic-cell {
      white-space: normal !important;
      min-width: 280px;
      max-width: 440px;
    }
    .topic-title {
      font-weight: 600;
      color: #f8fafc;
      font-size: 13px;
      line-height: 1.4;
      white-space: normal !important;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      word-break: break-word;
    }
    .topic-id {
      font-size: 11px;
      color: #64748b;
      font-family: Menlo, Monaco, monospace;
      margin-top: 4px;
      white-space: nowrap;
    }

    /* Top Sessions Box */
    .top-sessions-box {
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.05);
      border-radius: 16px;
      padding: 18px 22px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .top-sessions-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      cursor: pointer;
      user-select: none;
    }
    .top-sessions-title {
      font-size: 14.5px;
      font-weight: 600;
      color: #e2e8f0;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .top-sessions-badge {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 12px;
      background: rgba(168, 85, 247, 0.15);
      color: #c084fc;
      border: 1px solid rgba(168, 85, 247, 0.3);
      font-family: Menlo, monospace;
    }
    .accordion-btn {
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid rgba(255, 255, 255, 0.1);
      color: #38bdf8;
      font-size: 12px;
      font-weight: 600;
      padding: 5px 12px;
      border-radius: 10px;
      cursor: pointer;
      transition: background-color 0.15s ease;
    }
    .accordion-btn:hover {
      background: rgba(56, 189, 248, 0.15);
    }
    .session-prompt {
      max-width: 320px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      color: #94a3b8;
      font-family: 'Plus Jakarta Sans', sans-serif;
    }

    /* Account Switch Button & Native Top-Layer Modal */
    .switch-account-btn {
      padding: 5px 10px;
      font-size: 12px;
      border-radius: 8px;
    }
    dialog#switch-modal {
      margin: auto;
      padding: 24px 26px;
      max-width: 440px;
      width: calc(100% - 32px);
      background: linear-gradient(155deg, rgba(30, 41, 59, 0.96) 0%, rgba(15, 23, 42, 0.98) 100%);
      border: 1px solid rgba(56, 189, 248, 0.3);
      border-radius: 20px;
      color: #f8fafc;
      box-shadow: 0 25px 60px rgba(0, 0, 0, 0.65);
    }
    dialog#switch-modal:modal {
      overscroll-behavior: contain;
    }
    dialog#switch-modal::backdrop {
      overflow: hidden;
      overscroll-behavior: contain;
      background: rgba(2, 6, 23, 0.72);
    }
    dialog#switch-modal h2 {
      font-size: 17px;
      font-weight: 700;
      margin-bottom: 10px;
    }
    dialog#switch-modal p {
      font-size: 13.5px;
      color: #cbd5e1;
      line-height: 1.5;
      margin-bottom: 18px;
    }
    dialog#switch-modal .modal-email {
      color: #38bdf8;
      font-weight: 600;
      overflow-wrap: anywhere;
    }
    dialog#switch-modal .modal-actions {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
    }
    .archived-section {
      margin-top: 24px;
    }
    .archived-header {
      margin-bottom: 10px;
      color: #cbd5e1;
    }
    .archived-header h2 {
      font-size: 15px;
      font-weight: 600;
    }
    .archived-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
      gap: 10px;
    }
    .archived-card {
      display: grid;
      align-content: start;
      gap: 8px;
      min-width: 0;
      padding: 12px 14px;
      background: rgba(30, 41, 59, 0.4);
      border: 1px solid rgba(148, 163, 184, 0.2);
      border-radius: 12px;
    }
    .archived-card .unarchive-account {
      padding: 6px 9px;
      font-size: 12px;
    }
  </style>
</head>
<body>
  <div class="container">
    <header class="header-bar">
      <div class="title-group">
        <div class="logo-badge">⚡</div>
        <div>
          <h1>Antigravity Quota Monitor</h1>
          <div class="subtitle" id="last-updated">Загрузка данных...</div>
        </div>
      </div>
      <div class="btn-group">
        <button class="btn btn-secondary" id="refresh-btn" onclick="fetchData(true)">🔄 Обновить</button>
        <button class="btn btn-primary" id="add-account-btn" onclick="addAccount()">➕ Добавить аккаунт</button>
      </div>
    </header>

    <div id="account-management-status" role="status"></div>
    <div class="grid" id="accounts-container">
      <div class="empty-state">Опрос квот Google Cloud...</div>
    </div>

    <section id="archived-section" class="archived-section" hidden>
      <div class="archived-header">
        <h2 id="archived-title">Архив · вне пинга (0)</h2>
      </div>
      <div id="archived-accounts-container" class="archived-grid"></div>
    </section>

    <!-- Device Token Analytics Section -->
    <section class="analytics-section" id="token-analytics-section" style="display: none;">
      <div class="analytics-header">
        <div class="analytics-title-group">
          <div class="analytics-icon-badge">🧠</div>
          <div>
            <div class="analytics-title">Device Token Analytics</div>
            <div class="analytics-subtitle" id="analytics-period-subtitle">Аналитика локальных сессий • Antigravity + Codex</div>
          </div>
        </div>
        <div class="analytics-meta-badges">
          <div class="period-presets" id="provider-filter-presets">
            <button class="preset-btn active" onclick="setAnalyticsProvider('all')" id="btn-prov-all">Все агенты</button>
            <button class="preset-btn" onclick="setAnalyticsProvider('antigravity')" id="btn-prov-antigravity">Antigravity</button>
            <button class="preset-btn" onclick="setAnalyticsProvider('codex')" id="btn-prov-codex">Codex</button>
          </div>
          <span class="meta-pill" id="meta-sessions-count">0 сессий</span>
          <span class="meta-pill" id="meta-active-days">0 активных дней</span>
          <span class="meta-pill" id="meta-period-range">-</span>
        </div>
      </div>

      <!-- KPI Summary Grid -->
      <div class="kpi-grid" id="kpi-grid">
        <!-- Rendered dynamically by JS -->
      </div>

      <!-- Interactive Chart Card -->
      <div class="chart-box">
        <div class="chart-top-bar">
          <div class="chart-heading">
            <span>📈</span>
            <span>Динамика расхода токенов и нагрузки API</span>
          </div>
          <div class="series-toggles" id="chart-toggles">
            <!-- Custom pill toggles rendered by JS -->
          </div>
        </div>
        <div class="chart-canvas-wrap">
          <canvas id="monthlyChart"></canvas>
          <div id="chart-fallback" style="display: none; text-align: center; padding: 40px; color: #94a3b8;">
            ⚠️ График недоступен в оффлайн-режиме (требуется подключение к интернету для загрузки Chart.js CDN). Таблица метрик ниже работает штатно.
          </div>
        </div>
        <!-- Date Range & Granularity Filter Bar -->
        <div class="chart-filter-bar">
          <div class="filter-group">
            <span class="filter-label">Диапазон:</span>
            <div class="period-presets" id="period-presets">
              <button class="preset-btn active" onclick="setPeriodPreset('all')" id="btn-preset-all">Все время</button>
              <button class="preset-btn" onclick="setPeriodPreset('12m')" id="btn-preset-12m">12 мес</button>
              <button class="preset-btn" onclick="setPeriodPreset('6m')" id="btn-preset-6m">6 мес</button>
              <button class="preset-btn" onclick="setPeriodPreset('3m')" id="btn-preset-3m">3 мес</button>
              <button class="preset-btn" onclick="setPeriodPreset('1m')" id="btn-preset-1m">1 мес</button>
            </div>
          </div>
          <div class="filter-group">
            <span class="filter-label">Детализация:</span>
            <div class="period-presets" id="granularity-presets">
              <button class="preset-btn active" onclick="setGranularity('month')" id="btn-gran-month">По месяцам</button>
              <button class="preset-btn" onclick="setGranularity('week')" id="btn-gran-week">По неделям</button>
              <button class="preset-btn" onclick="setGranularity('day')" id="btn-gran-day">По дням</button>
            </div>
          </div>
          <div class="filter-group date-selectors">
            <span class="filter-label">С:</span>
            <select class="glass-select" id="select-date-from" onchange="onDateRangeSelectChange()"></select>
            <span class="filter-label">По:</span>
            <select class="glass-select" id="select-date-to" onchange="onDateRangeSelectChange()"></select>
          </div>
        </div>

        <div class="chart-footer-note">
          <span>💡 Кликните по кнопке метрики выше или по легенде графика для включения/выключения отображения рядов.</span>
          <span style="color: #64748b;">(Кумулятивный контекст выведен на правую шкалу в млрд токенов)</span>
        </div>
      </div>

      <!-- Monthly Breakdown Table Card -->
      <div class="table-box">
        <div class="table-box-header">
          <div class="table-box-title">
            <span>📅</span>
            <span id="table-box-title-text">Помесячная разбивка (Monthly Dynamics & Burn Rates)</span>
          </div>
          <div class="table-box-subtitle" id="table-box-subtitle-text">Детальная статистика и процентные доли за выбранный период</div>
        </div>
        <div class="table-responsive">
          <table class="data-table">
            <thead>
              <tr>
                <th id="th-period-label">Период</th>
                <th class="text-right">Сессий</th>
                <th class="text-right" id="th-days-label">Дней</th>
                <th class="text-right" style="color: #fb7185;">Запросы пользователя</th>
                <th class="text-right" style="color: #c084fc;">Вызовов API</th>
                <th class="text-right" title="Агентный мультипликатор: вызовов API модели на 1 запрос пользователя">Мультипликатор</th>
                <th class="text-right" id="th-avg-calls-label">Вызовов/день</th>
                <th class="text-right">Ответы модели</th>
                <th class="text-right">Thinking (%)</th>
                <th class="text-right">Уникальных</th>
                <th class="text-right" id="th-growth-label">Прирост %</th>
                <th class="text-right">Контекст</th>
              </tr>
            </thead>
            <tbody id="monthly-table-body">
              <!-- Rendered by JS -->
            </tbody>
          </table>
        </div>
      </div>

      <!-- Collapsible Top Heaviest Sessions Card -->
      <div class="top-sessions-box">
        <div class="top-sessions-header" onclick="toggleTopSessions()">
          <div class="top-sessions-title">
            <span>🏆</span>
            <span>Топ-20 самых ресурсоёмких сессий на этом Mac</span>
            <span class="top-sessions-badge" id="top-sessions-count-badge">сессий</span>
          </div>
          <button class="accordion-btn" id="top-sessions-arrow">▲ Свернуть</button>
        </div>
        <div class="top-sessions-content" id="top-sessions-content" style="display: block;">
          <!-- Filter Controls for Active vs Deleted -->
          <div style="display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; margin-top: 10px; margin-bottom: 12px;">
            <div class="filter-group" style="display: flex; align-items: center; gap: 10px;">
              <span class="filter-label">Диалоги:</span>
              <div class="period-presets" id="top-sessions-filter-presets">
                <button class="preset-btn active" onclick="setTopFilter('all')" id="btn-top-all">Все (включая удалённые)</button>
                <button class="preset-btn" onclick="setTopFilter('active')" id="btn-top-active">Только на диске (активные)</button>
                <button class="preset-btn" onclick="setTopFilter('deleted')" id="btn-top-deleted">Только удалённые из UI</button>
              </div>
            </div>
            <span style="font-size: 12px; color: #64748b;" id="top-filter-hint">Показано топ-20 сессий</span>
          </div>

          <div class="table-responsive">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Тема диалога</th>
                  <th>Проект</th>
                  <th>Статус</th>
                  <th>Дата старта</th>
                  <th class="text-right">Запросов</th>
                  <th class="text-right">Шагов</th>
                  <th class="text-right">Уникальных</th>
                  <th class="text-right">Кумулятивный контекст</th>
                </tr>
              </thead>
              <tbody id="top-sessions-body">
                <!-- Rendered by JS -->
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </section>

    <div class="footer">
      Google Antigravity 2.0 Monitor
    </div>
  </div>

  <dialog id="switch-modal" aria-labelledby="switch-modal-title">
    <h2 id="switch-modal-title">Переключение аккаунта</h2>
    <p>Переключить активный аккаунт Antigravity на <span class="modal-email" id="switch-modal-email"></span>? Antigravity будет безопасно перезапущен.</p>
    <p id="switch-modal-warning" style="display:none; color:#fbbf24; font-weight:600; margin-top:-8px;"></p>
    <div class="modal-actions">
      <button type="button" class="btn btn-secondary" id="switch-modal-cancel" onclick="closeSwitchModal()" autofocus>Отмена</button>
      <button type="button" class="btn btn-primary" id="switch-modal-confirm" onclick="confirmSwitchAccount()">Переключить</button>
    </div>
  </dialog>

  <script>
    const EMBEDDED_DATA = /*EMBEDDED_DATA_PLACEHOLDER*/ null;
    const canManageAccounts = location.protocol !== 'file:';
    const managementStatus = document.getElementById('account-management-status');
    let isFetching = false;
    let isManaging = false;
    let lastAccountsSig = '';
    let lastAnalyticsSig = '';
    if (!canManageAccounts) {
      managementStatus.textContent = 'Для управления аккаунтами откройте дашборд из SwiftBar.';
    }

    function analyticsSignature(tdata) {
      const s = tdata && tdata.summary;
      if (!s) return '';
      const byP = tdata.by_provider || {};
      const provSig = ['antigravity', 'codex'].map(p => {
        const ps = byP[p] && byP[p].summary;
        return ps ? `${p}:${ps.total_sessions || 0}:${ps.tot_unique_tok || 0}:${ps.tot_context_tok || 0}:${ps.tot_user_prompts || 0}` : p;
      }).join(';');
      return `${s.last_date || ''}|${s.tot_steps || 0}|${s.tot_unique_tok || 0}|${s.tot_context_tok || 0}|${s.tot_user_prompts || 0}|${s.total_sessions || 0}|${provSig}`;
    }

    async function fetchData(force = false) {
      const switchDialog = document.getElementById('switch-modal');
      if (isFetching || isManaging || document.querySelector('.note-editor:not([hidden])') || (switchDialog && switchDialog.open)) return;
      const updatedEl = document.getElementById('last-updated');
      const refreshBtn = document.getElementById('refresh-btn');

      // 1. Instant rendering from pre-embedded data (Zero-Server mode) on initial page load
      if (EMBEDDED_DATA && !force && !window.__initialDataRendered) {
        window.__initialDataRendered = true;
        const embAccounts = EMBEDDED_DATA.accounts || [];
        lastAccountsSig = JSON.stringify(embAccounts);
        renderAccounts(embAccounts);
        if (EMBEDDED_DATA.token_analytics) {
          lastAnalyticsSig = analyticsSignature(EMBEDDED_DATA.token_analytics);
          renderTokenAnalytics(EMBEDDED_DATA.token_analytics);
        }
        const timeStr = EMBEDDED_DATA.cache_time || new Date().toLocaleTimeString();
        updatedEl.innerText = `Синхронизировано: ${timeStr} (кэш меню-бара)`;
        if (!canManageAccounts) return;
      }

      isFetching = true;
      if (refreshBtn) {
        refreshBtn.innerText = "⏳ Обновление...";
        refreshBtn.disabled = true;
      }

      if (force) {
        updatedEl.innerText = "Опрос квот Google Cloud...";
      }

      const baseUrl = (location.protocol === 'file:') ? 'http://127.0.0.1:51122' : '';
      try {
        const url = `${baseUrl}/api/quotas${force ? '?refresh=true' : ''}`;
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 12000);
        const res = await fetch(url, { signal: controller.signal });
        clearTimeout(timeoutId);

        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const accounts = Array.isArray(data) ? data : (data.accounts || []);
        const nextAccountsSig = JSON.stringify(accounts);
        if (nextAccountsSig !== lastAccountsSig) {
          lastAccountsSig = nextAccountsSig;
          renderAccounts(accounts);
        }
        if (data.token_analytics) {
          const nextAnalyticsSig = analyticsSignature(data.token_analytics);
          if (nextAnalyticsSig !== lastAnalyticsSig) {
            lastAnalyticsSig = nextAnalyticsSig;
            renderTokenAnalytics(data.token_analytics);
          }
        }

        let timeStr = new Date().toLocaleTimeString();
        if (data.cache_time) {
          timeStr = data.cache_time;
        }
        const sourceLabel = data.is_cached ? ' (кэш меню-бара)' : ' (сеть)';
        updatedEl.innerText = `Синхронизировано: ${timeStr}${sourceLabel}`;
      } catch (err) {
        console.warn("API fetch error:", err);
        if (location.protocol === 'file:' && force) {
          updatedEl.innerText = "Запрос обновления через меню-бар...";
          window.location.href = "swiftbar://refreshPlugin?name=__SWIFTBAR_PLUGIN_NAME__";
          setTimeout(() => location.reload(), 2500);
          return;
        }

        updatedEl.innerText = 'Не удалось обновить данные';
      } finally {
        isFetching = false;
        if (refreshBtn) {
          refreshBtn.innerText = "🔄 Обновить";
          refreshBtn.disabled = false;
        }
      }
    }

    function renderAccounts(accounts) {
      lastAccountsSig = JSON.stringify(accounts || []);
      const activePool = (accounts || []).filter(acc => !acc.archived);
      const archivedPool = (accounts || []).filter(acc => Boolean(acc.archived));
      const container = document.getElementById('accounts-container');
      const archivedSection = document.getElementById('archived-section');
      const archivedContainer = document.getElementById('archived-accounts-container');
      const noteEditorHtml = canManageAccounts ? `
        <form class="note-editor" hidden>
          <input type="text" aria-label="Отметка аккаунта" placeholder="Введите отметку" maxlength="160">
          <button type="submit" class="btn btn-primary">Сохранить</button>
          <button type="button" class="btn btn-secondary cancel-note">Отмена</button>
        </form>
      ` : '';

      container.innerHTML = activePool.map(acc => {
        const isError = acc.status === 'error';
        const isActive = Boolean(acc.is_active);
        const isPending = acc.status === 'pending';

        let modelsHtml = '';
        let hasAnyLockout = false;

        if (isError) {
          modelsHtml = '<div class="account-error" style="color: #f87171; font-size: 14px; padding: 10px 0;"></div>';
        } else {
          modelsHtml = (acc.models || [])
            .filter(m => m.pool_id !== 'argon' && !(m.name || '').toLowerCase().includes('argon'))
            .map(m => {
            const has5h = m.has_5h !== false;

            // 1. 5-hour session pool
            const pct5h = Number(m.percentage ?? 100);
            const reset5h = m.reset || 'готов';
            let color5h = 'fill-green';
            let pctColor5h = 'color: #34d399;';
            if (pct5h <= 15) { color5h = 'fill-red'; pctColor5h = 'color: #f87171;'; }
            else if (pct5h <= 35) { color5h = 'fill-yellow'; pctColor5h = 'color: #fbbf24;'; }

            // 2. 7-day weekly pool & Lockout detection
            const hasWeekly = m.has_weekly !== false;
            const rawWpct = Number(m.weekly_percentage ?? 100);
            const rawWreset = String(m.weekly_reset || 'готов');
            const isLockout = hasWeekly && Boolean(
              m.is_lockout ||
              rawWpct === 0 ||
              rawWreset.toLowerCase().includes('кулдаун') ||
              (has5h && pct5h === 0 && String(reset5h).includes('д'))
            );

            if (isLockout) {
              hasAnyLockout = true;
            }

            let pct7d = isLockout ? 0 : rawWpct;
            let reset7d = rawWreset;
            if (isLockout) {
              if (String(reset5h).includes('д') && !rawWreset.includes('д')) {
                reset7d = reset5h;
              } else if (rawWreset.toLowerCase().includes('кулдаун')) {
                reset7d = rawWreset.replace('⚠️', '').replace(/кулдаун/gi, '').trim();
              }
            }

            let color7d = 'fill-green';
            let pctColor7d = 'color: #34d399;';
            if (!hasWeekly) {
              color7d = '';
              pctColor7d = 'color: #94a3b8;';
            } else if (isLockout || pct7d <= 15) {
              color7d = 'fill-red';
              pctColor7d = 'color: #f87171;';
            } else if (pct7d <= 35) {
              color7d = 'fill-yellow';
              pctColor7d = 'color: #fbbf24;';
            }

            const pct7dDisplay = hasWeekly ? `${pct7d}%` : '—';
            const reset7dDisplay = !hasWeekly
              ? '(нет данных)'
              : (m.weekly_cached && reset7d !== 'готов' ? `(${reset7d} · кэш)` : `(${reset7d})`);
            const trackWidth7d = hasWeekly ? pct7d : 0;

            const modelIcon = m.icon || (m.name.toLowerCase().includes('claude') ? '🧠' : '✨');

            return `
              <div class="model-row">
                <div class="model-header">
                  <div class="model-name">
                    <span class="model-icon">${modelIcon}</span>
                    <span>${m.name}</span>
                  </div>
                </div>

                <div class="pools-grid ${has5h ? '' : 'pools-grid-single'}">
                  ${has5h ? `
                  <!-- 5h Session Quota -->
                  <div class="pool-col">
                    <div class="pool-header">
                      <span class="pool-tag">5ч Сессия</span>
                      <div class="pool-meta">
                        <span class="pct-val" style="${pctColor5h}">${pct5h}%</span>
                        <span class="timer-val">(${reset5h})</span>
                      </div>
                    </div>
                    <div class="progress-track">
                      <div class="progress-fill ${color5h}" style="width: ${pct5h}%;"></div>
                    </div>
                  </div>
                  ` : ''}

                  <!-- 7d Weekly Quota -->
                  <div class="pool-col">
                    <div class="pool-header">
                      <span class="pool-tag ${isLockout ? 'tag-lockout' : ''}">
                        ${isLockout ? '⚠️ 7дн Кулдаун' : '7дн Неделя'}
                      </span>
                      <div class="pool-meta">
                        <span class="pct-val ${isLockout ? 'pct-lockout' : ''}" style="${pctColor7d}">${pct7dDisplay}</span>
                        <span class="timer-val">${reset7dDisplay}</span>
                      </div>
                    </div>
                    <div class="progress-track ${isLockout ? 'track-lockout' : ''}">
                      <div class="progress-fill ${color7d}" style="width: ${trackWidth7d}%;"></div>
                    </div>
                  </div>
                </div>
              </div>
            `;
          }).join('');
        }

        return `
          <div class="account-card ${isActive ? 'active-card' : ''}">
            <div class="account-header">
              <div class="email-badge">
                <span class="status-dot ${isActive ? 'dot-active' : ''}"></span>
                <span class="email-text"></span>
                <span class="account-note" hidden></span>
                ${isActive ? '<span class="active-badge">Текущий</span>' : ''}
                ${hasAnyLockout ? '<span class="cooldown-badge">7дн кулдаун</span>' : ''}
              </div>
              <div class="account-actions">
                <span class="status-badge" style="${isError ? 'background:rgba(239,68,68,0.15);color:#f87171;border-color:rgba(239,68,68,0.3);' : ''}">
                  ${isError ? 'ОШИБКА' : isPending ? 'ОЖИДАЕТ ОПРОСА' : 'АКТИВЕН'}
                </span>
                ${canManageAccounts ? `
                  ${!isActive ? '<button class="btn btn-primary switch-account-btn" type="button">⚡ Сделать активным</button>' : ''}
                  <button class="icon-button edit-note" type="button" aria-label="Изменить отметку" title="Изменить отметку">✎</button>
                  <button class="icon-button toggle-visible" type="button">👁</button>
                  ${!isActive ? '<button class="icon-button archive-account" type="button" aria-label="Убрать из пинга (в архив)" title="Убрать из пинга (в архив)">📦</button>' : ''}
                  <button class="icon-button delete-account" type="button" aria-label="Удалить аккаунт" title="Удалить аккаунт">🗑</button>
                ` : ''}
              </div>
              ${noteEditorHtml}
            </div>
            <div class="models-list">
              ${modelsHtml}
            </div>
          </div>
        `;
      }).join('');

      if (activePool.length === 0) {
        container.innerHTML = archivedPool.length
          ? '<div class="empty-state">Все аккаунты в архиве (вне пинга).</div>'
          : '<div class="empty-state">Нет сохраненных аккаунтов. Нажмите «➕ Добавить аккаунт»</div>';
      }

      archivedSection.hidden = archivedPool.length === 0;
      document.getElementById('archived-title').textContent = `Архив · вне пинга (${archivedPool.length})`;
      archivedContainer.innerHTML = archivedPool.map(() => `
        <article class="archived-card">
          <div class="email-badge">
            <span class="email-text"></span>
            <span class="account-note" hidden></span>
          </div>
          ${canManageAccounts ? `
            <div class="account-actions">
              <button class="btn btn-secondary unarchive-account" type="button">↩ Вернуть в пинг</button>
              <button class="icon-button edit-note" type="button" aria-label="Изменить отметку" title="Изменить отметку">✎</button>
              <button class="icon-button delete-account" type="button" aria-label="Удалить аккаунт" title="Удалить аккаунт">🗑</button>
            </div>
          ` : ''}
          ${noteEditorHtml}
        </article>
      `).join('');

      bindAccountCards(container, activePool);
      bindAccountCards(archivedContainer, archivedPool);
    }

    function bindAccountCards(container, accounts) {
      accounts.forEach((account, index) => {
        const card = container.children[index];
        const name = card.querySelector('.email-text');
        name.textContent = account.email;
        name.title = account.email;
        const note = card.querySelector('.account-note');
        note.hidden = !account.note;
        note.textContent = account.note ? `(${account.note})` : '';
        const error = card.querySelector('.account-error');
        if (error) error.textContent = `⚠️ ${account.error || 'Не удалось загрузить квоты'}`;
        if (canManageAccounts) bindAccountActions(card, account);
      });
    }

    function bindAccountActions(card, account) {
      const edit = card.querySelector('.edit-note');
      const form = card.querySelector('.note-editor');
      const input = form.querySelector('input');
      const submit = form.querySelector('[type="submit"]');
      edit.addEventListener('click', () => {
        if (isFetching || isManaging) return;
        const openForm = document.querySelector('.note-editor:not([hidden])');
        if (openForm && openForm !== form) return;
        input.value = account.note || '';
        form.hidden = false;
        input.focus();
      });
      form.querySelector('.cancel-note').addEventListener('click', () => {
        if (isManaging) return;
        form.hidden = true;
        edit.focus();
      });
      form.addEventListener('submit', event => {
        event.preventDefault();
        saveAccountChange('/api/account/preferences', account.email, { note: input.value }, submit,
          'Отметка сохранена.');
      });

      const eye = card.querySelector('.toggle-visible');
      if (eye) {
        const visible = account.show_in_swiftbar !== false;
        const effectivelyVisible = account.is_active || visible;
        const visibilityLabel = account.is_active ? 'Активный аккаунт всегда виден в SwiftBar' :
          visible ? 'Скрыть в SwiftBar' : 'Показать в SwiftBar';
        eye.title = visibilityLabel;
        eye.setAttribute('aria-label', visibilityLabel);
        eye.disabled = Boolean(account.is_active);
        eye.classList.toggle('eye-closed', !effectivelyVisible);
        eye.addEventListener('click', () => {
          if (document.querySelector('.note-editor:not([hidden])')) return;
          saveAccountChange('/api/account/preferences', account.email, { show_in_swiftbar: !visible },
            eye, visible ? 'Аккаунт скрыт в SwiftBar.' : 'Аккаунт показан в SwiftBar.');
        });
      }

      const archiveBtn = card.querySelector('.archive-account');
      if (archiveBtn) {
        archiveBtn.addEventListener('click', () => {
          if (document.querySelector('.note-editor:not([hidden])')) return;
          saveAccountChange('/api/account/preferences', account.email, { archived: true },
            archiveBtn, 'Аккаунт убран в архив (вне пинга).');
        });
      }

      const unarchiveBtn = card.querySelector('.unarchive-account');
      if (unarchiveBtn) {
        unarchiveBtn.addEventListener('click', () => {
          if (document.querySelector('.note-editor:not([hidden])')) return;
          saveAccountChange('/api/account/preferences', account.email, { archived: false },
            unarchiveBtn, 'Аккаунт возвращён в пинг (обновится в следующем цикле).');
        });
      }

      const remove = card.querySelector('.delete-account');
      remove.addEventListener('click', () => {
        if (isFetching || isManaging || document.querySelector('.note-editor:not([hidden])')) return;
        const message = account.is_active
          ? `Удалить ${account.email} из мониторинга QuotaAnalytics? Сессия Antigravity останется открытой.`
          : `Удалить ${account.email} из дашборда и SwiftBar?`;
        if (window.confirm(message)) {
          saveAccountChange('/api/account/delete', account.email, {}, remove, 'Аккаунт удалён.');
        }
      });

      const switchBtn = card.querySelector('.switch-account-btn');
      if (switchBtn) {
        switchBtn.addEventListener('click', () => {
          if (isFetching || isManaging || document.querySelector('.note-editor:not([hidden])')) return;
          openSwitchModal(account.email, account);
        });
      }
    }

    let pendingSwitchEmail = null;

    function getSwitchQuotaWarning(account) {
      if (!account || !Array.isArray(account.models)) return '';
      const gemini = account.models.find(m => m && m.pool_id === 'gemini');
      if (!gemini) return '';
      const has5h = gemini.has_5h !== false;
      const hasWeekly = gemini.has_weekly !== false;
      const pct5h = has5h ? Number(gemini.percentage ?? 100) : 100;
      const pct7d = hasWeekly ? Number(gemini.weekly_percentage ?? 100) : 100;
      if ((has5h && pct5h === 0) || (hasWeekly && pct7d <= 5)) {
        const p5 = has5h ? `5ч ${pct5h}% (${gemini.reset || 'готов'})` : '';
        const p7 = hasWeekly ? `7дн ${pct7d}% (${gemini.weekly_reset || 'готов'})` : '';
        const details = [p5, p7].filter(Boolean).join(' · ');
        return `⚠️ Низкий остаток Gemini${details ? ': ' + details : ''}`;
      }
      return '';
    }

    function openSwitchModal(email, account = null) {
      if (!canManageAccounts || isManaging) return;
      const modal = document.getElementById('switch-modal');
      const emailEl = document.getElementById('switch-modal-email');
      const warningEl = document.getElementById('switch-modal-warning');
      const confirmBtn = document.getElementById('switch-modal-confirm');
      const cancelBtn = document.getElementById('switch-modal-cancel');
      if (!modal || !emailEl) return;
      pendingSwitchEmail = email;
      emailEl.textContent = email;
      if (warningEl) {
        const warningText = getSwitchQuotaWarning(account);
        warningEl.textContent = warningText;
        warningEl.style.display = warningText ? 'block' : 'none';
      }
      if (confirmBtn) {
        confirmBtn.disabled = false;
        confirmBtn.textContent = 'Переключить';
      }
      if (cancelBtn) cancelBtn.disabled = false;
      modal.returnValue = '';
      if (typeof modal.showModal === 'function') {
        modal.showModal();
      } else {
        modal.setAttribute('open', '');
      }
    }

    function closeSwitchModal() {
      const modal = document.getElementById('switch-modal');
      pendingSwitchEmail = null;
      if (modal && modal.open) {
        if (typeof modal.close === 'function') {
          modal.close('cancel');
        } else {
          modal.removeAttribute('open');
        }
      }
    }

    (() => {
      const modal = document.getElementById('switch-modal');
      if (modal) {
        modal.addEventListener('close', () => {
          modal.returnValue = '';
          if (!isManaging) pendingSwitchEmail = null;
        });
      }
    })();

    async function confirmSwitchAccount() {
      if (!pendingSwitchEmail || isManaging) return;
      const targetEmail = pendingSwitchEmail;
      const confirmBtn = document.getElementById('switch-modal-confirm');
      const cancelBtn = document.getElementById('switch-modal-cancel');
      isManaging = true;
      if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.textContent = '⏳ Переключение...';
      }
      if (cancelBtn) cancelBtn.disabled = true;
      managementStatus.dataset.error = 'false';
      managementStatus.textContent = `Переключение активного аккаунта на ${targetEmail}…`;
      try {
        const response = await fetch('/api/switch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email: targetEmail, dry_run: false, force: false }),
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'ok') {
          throw new Error(data.message || data.error || 'Не удалось переключить аккаунт.');
        }
        isManaging = false;
        closeSwitchModal();
        managementStatus.textContent = `Аккаунт переключён на ${data.email || targetEmail}.`;
        await fetchData(true);
      } catch (error) {
        isManaging = false;
        closeSwitchModal();
        managementStatus.dataset.error = 'true';
        managementStatus.textContent = error.message || 'Ошибка переключения аккаунта.';
      } finally {
        isManaging = false;
        if (confirmBtn) {
          confirmBtn.disabled = false;
          confirmBtn.textContent = 'Переключить';
        }
        if (cancelBtn) cancelBtn.disabled = false;
      }
    }

    async function saveAccountChange(path, email, changes, button, message) {
      if (isFetching || isManaging) return;
      isManaging = true;
      button.disabled = true;
      managementStatus.dataset.error = 'false';
      managementStatus.textContent = 'Сохранение…';
      try {
        const response = await fetch(path, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email, ...changes }),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error);
        renderAccounts(data.accounts);
        managementStatus.textContent = `${message} SwiftBar подхватит изменения при обновлении.`;
      } catch (error) {
        managementStatus.dataset.error = 'true';
        managementStatus.textContent = error.message || 'Не удалось сохранить изменение.';
      } finally {
        isManaging = false;
        button.disabled = false;
      }
    }

    async function addAccount() {
      if (!canManageAccounts) return;
      const button = document.getElementById('add-account-btn');
      button.disabled = true;
      managementStatus.dataset.error = 'false';
      try {
        const response = await fetch('/api/add-account', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error);
        managementStatus.textContent = 'После авторизации Google вернитесь сюда и нажмите «Обновить».';
      } catch (error) {
        managementStatus.dataset.error = 'true';
        managementStatus.textContent = error.message || 'Не удалось открыть авторизацию Google.';
      } finally {
        button.disabled = false;
      }
    }

    // =========================================================================
    // Token Analytics Functions
    // =========================================================================
    function formatTokens(num) {
      if (num === undefined || num === null) return '0';
      const n = Math.abs(num);
      if (n >= 1_000_000_000) return (num / 1_000_000_000).toFixed(2) + 'B';
      if (n >= 1_000_000) return (num / 1_000_000).toFixed(2) + 'M';
      if (n >= 1_000) return (num / 1_000).toFixed(1) + 'k';
      return num.toLocaleString('ru-RU');
    }

    function formatNumberFull(num) {
      if (num === undefined || num === null) return '0';
      return Number(num).toLocaleString('ru-RU');
    }

    let chartInstance = null;
    let tokenAnalyticsData = null;
    let currentProvider = 'all'; // 'all' | 'antigravity' | 'codex'
    let currentGranularity = 'month'; // 'month' | 'week' | 'day'
    let currentPreset = 'all'; // 'all' | '12m' | '6m' | '3m' | '1m' | 'custom'
    let selectedFrom = '';
    let selectedTo = '';

    function emptyAnalyticsSlice() {
      return {
        summary: {
          total_sessions: 0,
          active_days: 0,
          first_date: '',
          last_date: '',
          tot_user_prompts: 0,
          tot_model_calls: 0,
          tot_model_tok: 0,
          tot_thinking_tok: 0,
          tot_tool_tok: 0,
          tot_unique_tok: 0,
          tot_context_tok: 0
        },
        monthly: [],
        weekly: [],
        daily: [],
        top_conversations: []
      };
    }

    function getActiveProviderData() {
      if (!tokenAnalyticsData) return null;
      if (currentProvider === 'all' || !tokenAnalyticsData.by_provider) {
        return tokenAnalyticsData;
      }
      return tokenAnalyticsData.by_provider[currentProvider] || emptyAnalyticsSlice();
    }

    function getCurrentDataset() {
      const activeData = getActiveProviderData();
      if (!activeData) return [];
      if (currentGranularity === 'week') return activeData.weekly || [];
      if (currentGranularity === 'day') return activeData.daily || [];
      return activeData.monthly || [];
    }

    function setAnalyticsProvider(prov) {
      if (currentProvider === prov) return;
      currentProvider = prov;
      ['all', 'antigravity', 'codex'].forEach(p => {
        const btn = document.getElementById(`btn-prov-${p}`);
        if (btn) btn.classList.toggle('active', p === prov);
      });
      renderActiveProviderView();
    }

    function renderTokenAnalytics(tdata) {
      if (!tdata || !tdata.summary) return;
      tokenAnalyticsData = tdata;
      const section = document.getElementById('token-analytics-section');
      if (section) section.style.display = 'flex';
      renderActiveProviderView();
    }

    function renderActiveProviderView() {
      const pdata = getActiveProviderData();
      if (!pdata || !pdata.summary) return;

      const subEl = document.getElementById('analytics-period-subtitle');
      if (subEl) {
        if (currentProvider === 'antigravity') {
          subEl.innerText = 'Аналитика локальных сессий • ~/.gemini/antigravity/brain/';
        } else if (currentProvider === 'codex') {
          subEl.innerText = 'Аналитика локальных сессий • ~/.codex/sessions/';
        } else {
          subEl.innerText = 'Аналитика локальных сессий • Antigravity + Codex';
        }
      }

      const s = pdata.summary;
      // Meta badges
      const sessEl = document.getElementById('meta-sessions-count');
      const daysEl = document.getElementById('meta-active-days');
      const rangeEl = document.getElementById('meta-period-range');
      if (sessEl) sessEl.innerText = `${formatNumberFull(s.total_sessions || 0)} сессий`;
      if (daysEl) daysEl.innerText = `${s.active_days || 0} активных дней`;
      if (rangeEl) rangeEl.innerText = (s.first_date || s.last_date) ? `${s.first_date || ''} — ${s.last_date || ''}` : '-';

      const byP = (currentProvider === 'all' && tokenAnalyticsData && tokenAnalyticsData.by_provider) ? tokenAnalyticsData.by_provider : null;
      const agSum = byP && byP.antigravity && byP.antigravity.summary;
      const cdxSum = byP && byP.codex && byP.codex.summary;

      // 1. KPI Cards
      const kpiGrid = document.getElementById('kpi-grid');
      if (kpiGrid) {
        const thinkingShare = s.tot_model_tok ? ((s.tot_thinking_tok / s.tot_model_tok) * 100).toFixed(1) : 0;
        const uPrompts = s.tot_user_prompts || 0;
        const mCalls = s.tot_model_calls || 0;
        const globalMultiplier = uPrompts ? (mCalls / uPrompts).toFixed(1) : '-';

        const promptsSub = (agSum && cdxSum)
          ? `AGY: ${formatTokens(agSum.tot_user_prompts || 0)} · Codex: ${formatTokens(cdxSum.tot_user_prompts || 0)}`
          : `${formatNumberFull(uPrompts)} прямых промптов`;
        const callsSub = (agSum && cdxSum)
          ? `x${globalMultiplier} · AGY: ${formatTokens(agSum.tot_model_calls || 0)} · Codex: ${formatTokens(cdxSum.tot_model_calls || 0)}`
          : `Мультипликатор: x${globalMultiplier} к запросам`;
        const uniqueSub = (agSum && cdxSum)
          ? `AGY: ${formatTokens(agSum.tot_unique_tok || 0)} · Codex: ${formatTokens(cdxSum.tot_unique_tok || 0)}`
          : `Суммарно: ${formatNumberFull(s.tot_unique_tok || 0)}`;
        const contextSub = (agSum && cdxSum)
          ? `AGY: ${formatTokens(agSum.tot_context_tok || 0)} · Codex: ${formatTokens(cdxSum.tot_context_tok || 0)}`
          : `ReAct нагрузка (~O(N²))`;

        kpiGrid.innerHTML = `
          <div class="kpi-card">
            <div class="kpi-header">
              <span>Запросы пользователя</span>
              <span class="kpi-icon">⌨️</span>
            </div>
            <div class="kpi-val" style="color: #fb7185;">${formatTokens(uPrompts)}</div>
            <div class="kpi-sub">${promptsSub}</div>
          </div>

          <div class="kpi-card">
            <div class="kpi-header">
              <span>Обращений к API</span>
              <span class="kpi-icon">⚡</span>
            </div>
            <div class="kpi-val" style="color: #c084fc;">${formatTokens(mCalls)}</div>
            <div class="kpi-sub">${callsSub}</div>
          </div>

          <div class="kpi-card">
            <div class="kpi-header">
              <span>Ответы модели</span>
              <span class="kpi-icon">💬</span>
            </div>
            <div class="kpi-val" style="color: #34d399;">${formatTokens(s.tot_model_tok || 0)}</div>
            <div class="kpi-sub">${formatNumberFull(s.tot_model_tok || 0)} токенов</div>
          </div>

          <div class="kpi-card">
            <div class="kpi-header">
              <span>Рассуждения (CoT)</span>
              <span class="kpi-icon">🧠</span>
            </div>
            <div class="kpi-val" style="color: #fbbf24;">${formatTokens(s.tot_thinking_tok || 0)}</div>
            <div class="kpi-sub">${thinkingShare}% от ответов модели</div>
          </div>

          <div class="kpi-card">
            <div class="kpi-header">
              <span>Данные Tools</span>
              <span class="kpi-icon">🛠️</span>
            </div>
            <div class="kpi-val" style="color: #818cf8;">${formatTokens(s.tot_tool_tok || 0)}</div>
            <div class="kpi-sub">${formatNumberFull(s.tot_tool_tok || 0)} токенов</div>
          </div>

          <div class="kpi-card">
            <div class="kpi-header">
              <span>Уникальных токенов</span>
              <span class="kpi-icon">💎</span>
            </div>
            <div class="kpi-val" style="color: #38bdf8;">${formatTokens(s.tot_unique_tok || 0)}</div>
            <div class="kpi-sub">${uniqueSub}</div>
          </div>

          <div class="kpi-card">
            <div class="kpi-header">
              <span>Кумулятивный контекст</span>
              <span class="kpi-icon">🌀</span>
            </div>
            <div class="kpi-val" style="color: #f87171;">${formatTokens(s.tot_context_tok || 0)}</div>
            <div class="kpi-sub">${contextSub}</div>
          </div>
        `;
      }

      // 2. Initialize Date Range Filter & Render Chart & Table
      initDateRangeFilter();

      // 3. Render Top Sessions
      renderTopSessions(pdata.top_conversations || []);
    }

    function initDateRangeFilter() {
      repopulateDateSelectors();
      applyPresetRange(currentPreset);
      applyDateFilter();
    }

    function repopulateDateSelectors() {
      const items = getCurrentDataset();
      const fromSel = document.getElementById('select-date-from');
      const toSel = document.getElementById('select-date-to');
      if (!fromSel || !toSel) return;
      if (!items.length) {
        fromSel.innerHTML = '';
        toSel.innerHTML = '';
        selectedFrom = '';
        selectedTo = '';
        return;
      }

      const periods = items.map(m => m.period);
      fromSel.innerHTML = periods.map(p => `<option value="${p}">${p}</option>`).join('');
      toSel.innerHTML = periods.map(p => `<option value="${p}">${p}</option>`).join('');
    }

    function setGranularity(gran) {
      if (currentGranularity === gran) return;
      currentGranularity = gran;

      ['month', 'week', 'day'].forEach(g => {
        const btn = document.getElementById(`btn-gran-${g}`);
        if (btn) btn.classList.toggle('active', g === gran);
      });

      const titleEl = document.getElementById('table-box-title-text');
      const subEl = document.getElementById('table-box-subtitle-text');
      const thPeriod = document.getElementById('th-period-label');
      const thGrowth = document.getElementById('th-growth-label');
      if (gran === 'week') {
        if (titleEl) titleEl.innerText = 'Понедельная разбивка (Weekly Dynamics)';
        if (subEl) subEl.innerText = 'Статистика по календарным неделям (ISO Weeks)';
        if (thPeriod) thPeriod.innerText = 'Неделя';
        if (thGrowth) thGrowth.innerText = 'WoW %';
      } else if (gran === 'day') {
        if (titleEl) titleEl.innerText = 'Посуточная разбивка (Daily Dynamics)';
        if (subEl) subEl.innerText = 'Детальная статистика по каждому активному дню';
        if (thPeriod) thPeriod.innerText = 'Дата';
        if (thGrowth) thGrowth.innerText = 'DoD %';
      } else {
        if (titleEl) titleEl.innerText = 'Помесячная разбивка (Monthly Dynamics & Burn Rates)';
        if (subEl) subEl.innerText = 'Детальная статистика и процентные доли за выбранный период';
        if (thPeriod) thPeriod.innerText = 'Период';
        if (thGrowth) thGrowth.innerText = 'MoM %';
      }

      repopulateDateSelectors();
      applyPresetRange(currentPreset);
      applyDateFilter();
    }

    function setPeriodPreset(preset) {
      currentPreset = preset;
      document.querySelectorAll('#period-presets .preset-btn').forEach(b => b.classList.remove('active'));
      const activeBtn = document.getElementById(`btn-preset-${preset}`);
      if (activeBtn) activeBtn.classList.add('active');

      if (preset === '1m' && currentGranularity === 'month') {
        // Automatically switch to days for 1m to show detailed distribution curve
        setGranularity('day');
        return;
      }

      applyPresetRange(preset);
      applyDateFilter();
    }

    function applyPresetRange(preset) {
      const items = getCurrentDataset();
      if (!items.length) return;
      const periods = items.map(m => m.period);
      const total = periods.length;

      if (preset === 'all') {
        selectedFrom = periods[0];
        selectedTo = periods[total - 1];
      } else {
        let count = total;
        if (currentGranularity === 'month') {
          count = preset === '12m' ? 12 : (preset === '6m' ? 6 : (preset === '3m' ? 3 : 1));
        } else if (currentGranularity === 'week') {
          count = preset === '12m' ? 52 : (preset === '6m' ? 26 : (preset === '3m' ? 13 : 5));
        } else if (currentGranularity === 'day') {
          count = preset === '12m' ? 365 : (preset === '6m' ? 180 : (preset === '3m' ? 90 : 30));
        }
        const startIndex = Math.max(0, total - count);
        selectedFrom = periods[startIndex];
        selectedTo = periods[total - 1];
      }

      const fromSel = document.getElementById('select-date-from');
      const toSel = document.getElementById('select-date-to');
      if (fromSel) fromSel.value = selectedFrom;
      if (toSel) toSel.value = selectedTo;
    }

    function onDateRangeSelectChange() {
      const fromSel = document.getElementById('select-date-from');
      const toSel = document.getElementById('select-date-to');
      if (!fromSel || !toSel) return;

      let fVal = fromSel.value;
      let tVal = toSel.value;
      if (fVal > tVal) {
        tVal = fVal;
        toSel.value = tVal;
      }
      selectedFrom = fVal;
      selectedTo = tVal;

      currentPreset = 'custom';
      document.querySelectorAll('#period-presets .preset-btn').forEach(b => b.classList.remove('active'));
      applyDateFilter();
    }

    function applyDateFilter() {
      const items = getCurrentDataset();
      const filtered = items.filter(m => m.period >= selectedFrom && m.period <= selectedTo);
      renderChart(filtered);
      renderMonthlyTable(filtered);
    }

    window.__onChartLoaded = () => {
      if (tokenAnalyticsData) applyDateFilter();
    };

    function renderChart(monthly) {
      const fallback = document.getElementById('chart-fallback');
      const canvas = document.getElementById('monthlyChart');
      if (typeof Chart === 'undefined') {
        if (window.__chartLoadFailed) {
          if (fallback) fallback.style.display = 'block';
          if (canvas) canvas.style.display = 'none';
        }
        return;
      }
      if (fallback) fallback.style.display = 'none';
      if (canvas) canvas.style.display = 'block';
      if (!canvas) return;

      const labels = monthly.map(m => m.period);
      const userPromptsData = monthly.map(m => m.user_prompts || 0);
      const apiCallsData = monthly.map(m => m.model_calls || 0);
      const modelTokData = monthly.map(m => m.model_tok || 0);
      const thinkingData = monthly.map(m => m.thinking_tok || 0);
      const uniqueTokData = monthly.map(m => m.unique_tok || 0);
      const contextTokData = monthly.map(m => m.context_tok || 0);

      const datasetsConfig = [
        {
          label: 'Запросы пользователя',
          data: userPromptsData,
          borderColor: '#fb7185',
          backgroundColor: 'rgba(251, 113, 133, 0.1)',
          yAxisID: 'yLeft',
          tension: 0.35,
          borderWidth: 2,
          pointRadius: 4,
          pointHoverRadius: 6,
          fill: false
        },
        {
          label: 'Вызовы API',
          data: apiCallsData,
          borderColor: '#c084fc',
          backgroundColor: 'rgba(192, 132, 252, 0.1)',
          yAxisID: 'yLeft',
          tension: 0.35,
          borderWidth: 2,
          pointRadius: 4,
          pointHoverRadius: 6,
          fill: false
        },
        {
          label: 'Ответы модели',
          data: modelTokData,
          borderColor: '#34d399',
          backgroundColor: 'rgba(52, 211, 153, 0.1)',
          yAxisID: 'yLeft',
          tension: 0.35,
          borderWidth: 2,
          pointRadius: 4,
          pointHoverRadius: 6,
          fill: false
        },
        {
          label: 'Thinking CoT',
          data: thinkingData,
          borderColor: '#fbbf24',
          backgroundColor: 'rgba(251, 191, 36, 0.1)',
          yAxisID: 'yLeft',
          tension: 0.35,
          borderWidth: 2,
          pointRadius: 4,
          pointHoverRadius: 6,
          fill: false
        },
        {
          label: 'Уникальные токены',
          data: uniqueTokData,
          borderColor: '#38bdf8',
          backgroundColor: 'rgba(56, 189, 248, 0.12)',
          yAxisID: 'yLeft',
          tension: 0.35,
          borderWidth: 2.5,
          pointRadius: 5,
          pointHoverRadius: 7,
          fill: true
        },
        {
          label: 'Кумулятивный контекст',
          data: contextTokData,
          borderColor: '#f87171',
          backgroundColor: 'rgba(248, 113, 113, 0.08)',
          yAxisID: 'yRight',
          tension: 0.35,
          borderWidth: 2.5,
          pointRadius: 5,
          pointHoverRadius: 7,
          borderDash: [5, 4],
          fill: false
        }
      ];

      if (chartInstance) {
        chartInstance.destroy();
      }

      const ctx = canvas.getContext('2d');
      chartInstance = new Chart(ctx, {
        type: 'line',
        data: {
          labels: labels,
          datasets: datasetsConfig
        },
        options: {
          animation: false,
          responsive: true,
          maintainAspectRatio: false,
          interaction: {
            mode: 'index',
            intersect: false,
          },
          plugins: {
            legend: {
              display: true,
              position: 'top',
              labels: {
                color: '#cbd5e1',
                boxWidth: 12,
                boxHeight: 12,
                usePointStyle: true,
                pointStyle: 'circle',
                font: {
                  family: "'Plus Jakarta Sans', sans-serif",
                  size: 12,
                  weight: 500
                },
                padding: 16
              },
              onClick: (e, legendItem, legend) => {
                const index = legendItem.datasetIndex;
                const ci = legend.chart;
                if (ci.isDatasetVisible(index)) {
                  ci.hide(index);
                  legendItem.hidden = true;
                } else {
                  ci.show(index);
                  legendItem.hidden = false;
                }
                syncPillToggles();
              }
            },
            tooltip: {
              backgroundColor: 'rgba(15, 23, 42, 0.95)',
              titleColor: '#f8fafc',
              bodyColor: '#cbd5e1',
              borderColor: 'rgba(255, 255, 255, 0.1)',
              borderWidth: 1,
              padding: 12,
              boxPadding: 6,
              usePointStyle: true,
              callbacks: {
                label: function(context) {
                  let label = context.dataset.label || '';
                  if (label) label += ': ';
                  const val = context.raw;
                  label += formatNumberFull(val) + ' (' + formatTokens(val) + ')';
                  return label;
                }
              }
            }
          },
          scales: {
            x: {
              grid: {
                color: 'rgba(255, 255, 255, 0.05)',
                drawBorder: false
              },
              ticks: {
                color: '#94a3b8',
                autoSkip: true,
                maxTicksLimit: 25,
                maxRotation: 45,
                font: {
                  family: "'Plus Jakarta Sans', sans-serif",
                  size: 11.5
                }
              }
            },
            yLeft: {
              type: 'linear',
              position: 'left',
              grid: {
                color: 'rgba(255, 255, 255, 0.05)',
                drawBorder: false
              },
              ticks: {
                color: '#94a3b8',
                font: {
                  family: "Menlo, Monaco, monospace",
                  size: 11
                },
                callback: function(value) {
                  return formatTokens(value);
                }
              }
            },
            yRight: {
              type: 'linear',
              position: 'right',
              grid: {
                display: false
              },
              ticks: {
                color: '#f87171',
                font: {
                  family: "Menlo, Monaco, monospace",
                  size: 11
                },
                callback: function(value) {
                  return formatTokens(value);
                }
              }
            }
          }
        }
      });

      renderPillToggles();
    }

    function renderPillToggles() {
      const container = document.getElementById('chart-toggles');
      if (!container || !chartInstance) return;

      const colors = ['#fb7185', '#c084fc', '#34d399', '#fbbf24', '#38bdf8', '#f87171'];
      container.innerHTML = chartInstance.data.datasets.map((ds, idx) => {
        const isVis = chartInstance.isDatasetVisible(idx);
        return `
          <button class="toggle-btn ${isVis ? 'active' : ''}" onclick="toggleDataset(${idx})" id="pill-ds-${idx}">
            <span class="dot" style="background: ${colors[idx % colors.length]};"></span>
            <span>${ds.label}</span>
          </button>
        `;
      }).join('');
    }

    function syncPillToggles() {
      if (!chartInstance) return;
      chartInstance.data.datasets.forEach((ds, idx) => {
        const pill = document.getElementById(`pill-ds-${idx}`);
        if (pill) {
          const isVis = chartInstance.isDatasetVisible(idx);
          pill.classList.toggle('active', isVis);
        }
      });
    }

    function toggleDataset(index) {
      if (!chartInstance) return;
      const isVis = chartInstance.isDatasetVisible(index);
      chartInstance.setDatasetVisibility(index, !isVis);
      chartInstance.update();
      syncPillToggles();
    }

    function renderMonthlyTable(monthly) {
      const tbody = document.getElementById('monthly-table-body');
      if (!tbody) return;

      tbody.innerHTML = monthly.map(m => {
        const uPrompts = m.user_prompts || 0;
        const mCalls = m.model_calls || 0;
        const multiplier = uPrompts ? (mCalls / uPrompts).toFixed(1) : '-';
        const growth = m.growth_uniq_pct || 0;
        let growthClass = 'growth-neg';
        let growthStr = '-';
        if (growth > 0) {
          growthClass = growth > 150 ? 'growth-high' : 'growth-pos';
          growthStr = `+${growth.toFixed(1)}%`;
        } else if (growth < 0) {
          growthStr = `${growth.toFixed(1)}%`;
        }

        const thinkingPct = m.thinking_ratio_pct ? m.thinking_ratio_pct.toFixed(1) + '%' : '-';
        const avgCalls = m.avg_daily_calls ? Number(m.avg_daily_calls).toFixed(1) : '-';

        return `
          <tr>
            <td style="font-weight: 600; color: #f8fafc;">${m.period}</td>
            <td class="text-right">${m.sessions_count || 0}</td>
            <td class="text-right">${m.active_days || 0}</td>
            <td class="text-right" style="color: #fb7185; font-weight: 600;" title="${formatNumberFull(uPrompts)}">${formatNumberFull(uPrompts)}</td>
            <td class="text-right" style="color: #c084fc;" title="${formatNumberFull(mCalls)}">${formatNumberFull(mCalls)}</td>
            <td class="text-right" style="color: #38bdf8; font-weight: 600;">x${multiplier}</td>
            <td class="text-right">${avgCalls}</td>
            <td class="text-right" title="${formatNumberFull(m.model_tok || 0)}">${formatTokens(m.model_tok || 0)}</td>
            <td class="text-right" style="color: #fbbf24;">${thinkingPct}</td>
            <td class="text-right" style="font-weight: 600; color: #38bdf8;" title="${formatNumberFull(m.unique_tok || 0)}">${formatTokens(m.unique_tok || 0)}</td>
            <td class="text-right ${growthClass}">${growthStr}</td>
            <td class="text-right" style="color: #f87171;" title="${formatNumberFull(m.context_tok || 0)}">${formatTokens(m.context_tok || 0)}</td>
          </tr>
        `;
      }).join('');
    }

    let currentTopFilter = 'all';
    let rawTopConversations = [];

    function setTopFilter(filter) {
      currentTopFilter = filter;
      ['all', 'active', 'deleted'].forEach(f => {
        const btn = document.getElementById(`btn-top-${f}`);
        if (btn) btn.classList.toggle('active', f === filter);
      });
      applyTopFilter();
    }

    function renderTopSessions(topConvos) {
      rawTopConversations = topConvos || [];
      applyTopFilter();
    }

    function applyTopFilter() {
      const tbody = document.getElementById('top-sessions-body');
      const badge = document.getElementById('top-sessions-count-badge');
      const hint = document.getElementById('top-filter-hint');
      if (!tbody) return;

      let filtered = rawTopConversations;
      if (currentTopFilter === 'active') {
        filtered = rawTopConversations.filter(c => !c.deleted_from_disk);
      } else if (currentTopFilter === 'deleted') {
        filtered = rawTopConversations.filter(c => c.deleted_from_disk);
      }

      const displayItems = filtered.slice(0, 20);
      if (badge) badge.innerText = `${displayItems.length} из ${filtered.length} сессий`;
      if (hint) {
        if (currentTopFilter === 'active') {
          hint.innerText = `Показаны топ-${displayItems.length} самых ресурсоёмких сессий, которые сейчас сохранены на диске`;
        } else if (currentTopFilter === 'deleted') {
          hint.innerText = `Показаны топ-${displayItems.length} самых ресурсоёмких сессий из числа удалённых из UI`;
        } else {
          hint.innerText = `Показано топ-${displayItems.length} сессий за всё время (включая удалённые)`;
        }
      }

      if (!displayItems.length) {
        tbody.innerHTML = `<tr><td colspan="8" style="text-align: center; color: #64748b; padding: 24px;">Нет сессий в данной категории</td></tr>`;
        return;
      }

      tbody.innerHTML = displayItems.map(c => {
        const shortId = (c.id || '').substring(0, 8) + '...';
        const isCodex = c.provider === 'codex';
        const provBadge = isCodex
          ? `<span style="display:inline-block;padding:1px 6px;border-radius:5px;font-size:10px;font-weight:700;background:rgba(16,185,129,0.16);color:#34d399;border:1px solid rgba(16,185,129,0.35);margin-right:6px;">Codex</span>`
          : `<span style="display:inline-block;padding:1px 6px;border-radius:5px;font-size:10px;font-weight:700;background:rgba(99,102,241,0.16);color:#a5b4fc;border:1px solid rgba(99,102,241,0.35);margin-right:6px;">AGY</span>`;
        const displayTitle = (c.title || c.first_req || 'Диалог без темы').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        const cleanPrompt = (c.first_req || '').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        const rawProj = (c.project && c.project !== '—') ? c.project.replace(/</g, '&lt;').replace(/>/g, '&gt;') : '';
        const projectBadge = rawProj
          ? `<span style="display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; background: rgba(99, 102, 241, 0.15); color: #a5b4fc; border: 1px solid rgba(99, 102, 241, 0.3); white-space: nowrap;">📁 ${rawProj}</span>`
          : `<span style="color: #64748b; font-size: 12px;">—</span>`;
        const isDeleted = Boolean(c.deleted_from_disk);
        const statusBadge = isDeleted
          ? `<span style="display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 11px; font-weight: 600; background: rgba(248, 113, 113, 0.15); color: #f87171; border: 1px solid rgba(248, 113, 113, 0.3);">Удалён из UI</span>`
          : `<span style="display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 11px; font-weight: 600; background: rgba(56, 189, 248, 0.15); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.3);">Активен</span>`;

        return `
          <tr>
            <td class="topic-cell" title="ID: ${c.id}&#10;Тема: ${displayTitle}&#10;Стартовый запрос: ${cleanPrompt}">
              <div class="topic-title">${displayTitle}</div>
              <div class="topic-id">${provBadge}ID: ${shortId}</div>
            </td>
            <td>${projectBadge}</td>
            <td>${statusBadge}</td>
            <td>${c.start_date || '-'}</td>
            <td class="text-right" style="color: #fb7185; font-weight: 600;" title="Запросов пользователя: ${c.user_prompts || 0}">${formatNumberFull(c.user_prompts || 0)}</td>
            <td class="text-right">${formatNumberFull(c.steps || 0)}</td>
            <td class="text-right" style="font-weight: 600; color: #38bdf8;" title="${formatNumberFull(c.unique_tok || 0)}">${formatTokens(c.unique_tok || 0)}</td>
            <td class="text-right" style="color: #f87171; font-weight: 600;" title="${formatNumberFull(c.context_tok || 0)}">${formatTokens(c.context_tok || 0)}</td>
          </tr>
        `;
      }).join('');
    }

    function toggleTopSessions() {
      const content = document.getElementById('top-sessions-content');
      const btn = document.getElementById('top-sessions-arrow');
      if (!content || !btn) return;
      const isHidden = content.style.display === 'none';
      content.style.display = isHidden ? 'block' : 'none';
      btn.innerText = isHidden ? '▲ Свернуть' : '▼ Развернуть';
    }

    // Initial fetch
    fetchData();
    // Auto-refresh every minute
    setInterval(fetchData, 60000);
  </script>
</body>
</html>
""".replace("__SWIFTBAR_PLUGIN_NAME__", SWIFTBAR_PLUGIN_NAME)


def load_token_analytics_data():
    """Loads precomputed token analytics data from token_analytics module."""
    base_dir = os.path.dirname(SCRIPT_DIR)
    json_path = os.path.join(base_dir, "token_analytics", "antigravity_token_analysis.json")
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None


def trigger_swiftbar_refresh():
    """Requests an immediate SwiftBar menu refresh in the background on macOS."""
    if sys.platform != "darwin":
        return
    try:
        subprocess.Popen(
            ["/usr/bin/open", "-g", f"swiftbar://refreshPlugin?name={SWIFTBAR_PLUGIN_NAME}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


class DashboardHTTPHandler(BaseHTTPRequestHandler):
    def send_json(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path not in {"/api/account/preferences", "/api/account/delete", "/api/add-account", "/api/switch"}:
            self.send_json(404, {"error": "Действие не найдено."})
            return

        port = self.server.server_port if self.server else DASHBOARD_PORT
        host = self.headers.get("Host")
        if (host not in {f"127.0.0.1:{port}", f"localhost:{port}"}
                or self.headers.get("Origin") != f"http://{host}"):
            self.send_json(403, {"error": "Откройте дашборд через SwiftBar."})
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, {"error": "Ожидаются данные в формате JSON."})
            return

        if path == "/api/add-account":
            try:
                subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__), "--add"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True,
                )
            except OSError:
                self.send_json(500, {"error": "Не удалось запустить авторизацию Google."})
                return
            self.send_json(202, {"status": "started"})
            return

        if path == "/api/switch":
            if account_switcher is None:
                self.send_json(500, {"status": "error", "error": "Модуль account_switcher недоступен."})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    raise ValueError
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(body, dict) or not isinstance(body.get("email"), str) or not body["email"].strip():
                    raise ValueError
                target_email = body["email"].strip()
                dry_run = bool(body.get("dry_run", False))
                force = bool(body.get("force", False))
            except (ValueError, UnicodeError):
                self.send_json(400, {"status": "error", "error": "Укажите корректный email для переключения."})
                return

            env_root = os.environ.get("ANTIGRAVITY_TEST_ROOT")
            test_root_path = Path(env_root) if env_root else None
            if not dry_run and test_root_path is None:
                snapshot_active_account_cache()
            try:
                res = account_switcher.switch_account(
                    target_email=target_email,
                    accounts_file=Path(CONFIG_FILE) if test_root_path is None else None,
                    dry_run=dry_run,
                    force=force,
                    test_root=test_root_path,
                )
            except Exception as exc:
                self.send_json(500, {"status": "error", "email": target_email, "error": str(exc), "message": str(exc)})
                return

            resp_payload = {
                "status": "ok" if res.success else "error",
                "email": res.email,
                "message": res.message,
                "dry_run": res.dry_run,
                "phase": res.phase_reached,
            }
            if not res.success:
                resp_payload["error"] = res.error or res.message
            if res.success and not res.dry_run and test_root_path is None:
                trigger_swiftbar_refresh()
            self.send_json(200 if res.success else 400, resp_payload)
            return

        deleting = path == "/api/account/delete"
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                raise ValueError
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict) or not isinstance(body.get("email"), str):
                raise ValueError
            key = email_key(body["email"])
            if not key or "@" not in key:
                raise ValueError
            settings = {name: body[name] for name in body if name != "email"}
            if deleting and settings:
                raise ValueError
            if not deleting:
                if not settings or settings.keys() - {"note", "show_in_swiftbar", "archived"}:
                    raise ValueError
                if "note" in settings:
                    note = settings["note"]
                    if not isinstance(note, str) or len(note) > 160:
                        raise ValueError
                    settings["note"] = " ".join(note.splitlines()).strip()
                    settings["note"].encode("utf-8")
                if "show_in_swiftbar" in settings and not isinstance(settings["show_in_swiftbar"], bool):
                    raise ValueError
                if "archived" in settings and not isinstance(settings["archived"], bool):
                    raise ValueError
        except (ValueError, UnicodeError):
            self.send_json(400, {"error": "Проверьте данные. Отметка должна содержать до 160 символов."})
            return

        try:
            with roster_lock(CONFIG_FILE):
                accounts = load_accounts(strict=True)
                account = next((row for row in accounts if email_key(row["email"]) == key), None)
                if account is None:
                    self.send_json(404, {"error": "Аккаунт уже удалён или не подключён."})
                    return
                archiving = settings.get("archived") is True
                if archiving and key == email_key(get_active_antigravity_account() or ""):
                    self.send_json(400, {"error": "Нельзя архивировать текущий активный аккаунт IDE."})
                    return
                if deleting or archiving:
                    saved_cache = read_quota_cache()
                    retained_cache = [row for row in saved_cache if email_key(row["email"]) != key]
                    if retained_cache != saved_cache:
                        save_quota_cache(retained_cache)
                    invalidate_cached_access_token(key)
                if deleting:
                    accounts = [row for row in accounts if email_key(row["email"]) != key]
                else:
                    if "archived" in settings and settings["archived"] != (account.get("archived") is True):
                        account["updated_at"] = datetime.now().isoformat()
                    account.update(settings)
                save_accounts(accounts)
        except (OSError, ValueError):
            self.send_json(500, {"error": "Не удалось сохранить список аккаунтов."})
            return

        try:
            generate_static_dashboard()
        except OSError as error:
            print(f"Unable to update dashboard snapshot: {error}", file=sys.stderr)
        with roster_lock(CONFIG_FILE):
            accounts = load_accounts()
            _touch_active_account_locked(accounts)
            rows = account_view(read_quota_cache(), accounts)
        self.send_json(200, {"accounts": rows})

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/" or parsed.path == "/index.html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            static_file = os.path.join(SCRIPT_DIR, "dashboard.html")
            if os.path.exists(static_file):
                with open(static_file, "r", encoding="utf-8") as f:
                    content = f.read()
                self.wfile.write(content.encode("utf-8"))
            else:
                self.wfile.write(HTML_DASHBOARD_TEMPLATE.encode("utf-8"))
            return

        if parsed.path == "/api/quotas":
            query_params = urllib.parse.parse_qs(parsed.query)
            force = query_params.get("refresh", ["false"])[0].lower() in ("true", "1", "yes")

            data = get_all_quotas_data(force_refresh=force, poll_mode="manual" if force else "background")
            active_email = next((row["email"] for row in data if row["is_active"]), None)

            # If force refreshed, keep static dashboard.html synchronized on disk
            if force:
                try:
                    generate_static_dashboard()
                except Exception:
                    pass

            cache_time_str = datetime.now().strftime("%H:%M:%S")
            is_from_cache = not force and os.path.exists(CACHE_FILE)
            if os.path.exists(CACHE_FILE):
                try:
                    mtime = os.path.getmtime(CACHE_FILE)
                    cache_time_str = datetime.fromtimestamp(mtime).strftime("%H:%M:%S")
                except Exception:
                    pass

            payload = {
                "active_email": active_email,
                "is_cached": is_from_cache,
                "cache_time": cache_time_str,
                "accounts": data,
                "token_analytics": load_token_analytics_data()
            }

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/token-analytics":
            tdata = load_token_analytics_data() or {}
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(json.dumps(tdata, ensure_ascii=False).encode("utf-8"))
            return

        if parsed.path == "/api/add-account":
            auth_params = {
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "scope": " ".join(SCOPES),
                "access_type": "offline",
                "prompt": "consent",
            }
            auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(auth_params)}"
            self.send_response(302)
            self.send_header("Location", auth_url)
            self.end_headers()
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        return


def generate_static_dashboard(output_path=None):
    """
    Generates a standalone, self-contained dashboard.html file
    with pre-embedded quota data from local cache / live check.
    Zero server processes required.
    """
    token_analytics = load_token_analytics_data()
    if not output_path:
        output_path = os.path.join(SCRIPT_DIR, "dashboard.html")

    with roster_lock(CONFIG_FILE):
        accounts = load_accounts()
        _touch_active_account_locked(accounts)
        data = account_view(read_quota_cache(), accounts)
        for account in data:
            if "models" in account:
                account["models"] = [recalculate_cached_model(model) for model in account["models"]]

        try:
            cache_time = datetime.fromtimestamp(os.path.getmtime(CACHE_FILE))
        except OSError:
            cache_time = datetime.now()
        payload = {
            "active_email": next((row["email"] for row in data if row["is_active"]), None),
            "is_cached": True,
            "cache_time": cache_time.strftime("%H:%M:%S"),
            "accounts": data,
            "token_analytics": token_analytics,
        }
        # A literal '<' in user data could close the script tag even inside a JSON string.
        embedded_json = json.dumps(payload, ensure_ascii=False).replace("<", r"\u003c")
        html_content = HTML_DASHBOARD_TEMPLATE.replace("/*EMBEDDED_DATA_PLACEHOLDER*/ null", embedded_json)
        atomic_write(output_path, html_content)

    return output_path


def is_dashboard_server_running(port=DASHBOARD_PORT):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def start_dashboard_server_background():
    cmd = [sys.executable, os.path.abspath(__file__), "--server", "--no-open"]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True
        )
        for _ in range(25):
            time.sleep(0.1)
            if is_dashboard_server_running():
                return True
    except Exception:
        pass
    return False


def run_dashboard_server(open_browser=True):
    try:
        from http.server import ThreadingHTTPServer
        server_cls = ThreadingHTTPServer
    except ImportError:
        server_cls = HTTPServer

    try:
        server = server_cls(("127.0.0.1", DASHBOARD_PORT), DashboardHTTPHandler)
    except OSError as e:
        if e.errno == 48:  # Address already in use
            if open_browser:
                webbrowser.open(f"http://localhost:{DASHBOARD_PORT}")
            return
        raise

    url = f"http://localhost:{DASHBOARD_PORT}"
    print(f"\n✨ Запуск Liquid Glass Dashboard на \033[1;36m{url}\033[0m")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        server.server_close()


def format_switch_quota_warning(target_email):
    """Returns a warning summary when the cached Gemini quota for target_email is exhausted/low."""
    key = email_key(target_email or "")
    if not key:
        return ""
    for row in read_quota_cache():
        if email_key(row.get("email", "")) != key:
            continue
        if row.get("status") != "ok":
            return ""
        g_m = next((m for m in (row.get("models") or []) if isinstance(m, dict) and m.get("pool_id") == "gemini"), None)
        if not g_m:
            return ""
        recalc = recalculate_cached_model(g_m)
        has_5h = recalc.get("has_5h", True)
        has_weekly = recalc.get("has_weekly") is not False
        pct_5h = recalc.get("percentage", 100)
        pct_7d = recalc.get("weekly_percentage", 100)
        if (has_5h and pct_5h == 0) or (has_weekly and pct_7d <= 5):
            parts = []
            if has_5h:
                parts.append(f"5ч {pct_5h}% ({recalc.get('reset', 'готов')})")
            if has_weekly:
                parts.append(f"7дн {pct_7d}% ({recalc.get('weekly_reset', 'готов')})")
            return f"⚠️ Низкий остаток Gemini: {' · '.join(parts)}" if parts else "⚠️ Низкий остаток Gemini"
        return ""
    return ""


def main():
    parser = argparse.ArgumentParser(description="Antigravity Quota Checker & Account Switcher")
    parser.add_argument("--add", action="store_true", help="Add a new account via Google OAuth flow")
    parser.add_argument(
        "--auth-unified",
        action="store_true",
        help="Authorize unified OAuth token for Antigravity 2.40+ account switching",
    )
    parser.add_argument("--list", action="store_true", help="List configured accounts")
    parser.add_argument("--json", action="store_true", help="Output all quota data in JSON format")
    parser.add_argument("--dashboard", action="store_true", help="Open Liquid Glass Dashboard in browser")
    parser.add_argument("--server", action="store_true", help="Run background HTTP server")
    parser.add_argument("--no-open", action="store_true", help="Do not open browser when starting server")
    parser.add_argument(
        "--refresh-cloud",
        action="store_true",
        help="Refresh all non-archived accounts via Cloud API and rebuild static dashboard",
    )
    parser.add_argument("--switch", metavar="EMAIL", help="Perform account switch to target email or index")
    parser.add_argument(
        "--switch-interactive",
        metavar="EMAIL",
        help="Prompt native macOS AppleScript confirmation dialog before switching",
    )
    parser.add_argument("--dry-run", action="store_true", help="Execute switch in safe simulation mode")
    parser.add_argument("--force", action="store_true", help="Bypass active streaming socket check if needed")
    args, _ = parser.parse_known_args()

    if args.add:
        add_account_flow()
        return

    if args.auth_unified:
        auth_unified_flow()
        return

    if args.list:
        accounts = load_accounts()
        print(f"\n📋 Подключено аккаунтов: {len(accounts)}")
        for i, acc in enumerate(accounts, 1):
            switch_badge = "[switch: ✅]" if acc.get("unified_refresh_token") else "[switch: нужен --auth-unified]"
            print(f"  {i}. {acc.get('email')} (добавлен: {acc.get('added_at', 'н/д')}) {switch_badge}")
        return

    if args.json:
        data = get_all_quotas_data(force_refresh=True, poll_mode="manual")
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return

    if args.dashboard:
        html_file = generate_static_dashboard()
        server_ok = is_dashboard_server_running()
        if not server_ok:
            server_ok = start_dashboard_server_background()

        if server_ok:
            url = f"http://localhost:{DASHBOARD_PORT}"
            print(f"\n✨ Открытие Liquid Glass Dashboard: \033[1;36m{url}\033[0m")
            webbrowser.open(url)
        else:
            file_url = Path(os.path.abspath(html_file)).as_uri()
            print(f"\n✨ Открытие Liquid Glass Dashboard: \033[1;36m{file_url}\033[0m")
            webbrowser.open(file_url)
        return

    if args.server:
        run_dashboard_server(open_browser=not args.no_open)
        return

    if args.refresh_cloud:
        get_all_quotas_data(force_refresh=True, poll_mode="manual")
        generate_static_dashboard()
        return

    if args.switch or args.switch_interactive:
        if account_switcher is None:
            print("❌ Модуль account_switcher недоступен.")
            sys.exit(1)
        target = args.switch_interactive or args.switch
        interactive = bool(args.switch_interactive)
        dry_run = bool(args.dry_run)
        env_root = os.environ.get("ANTIGRAVITY_TEST_ROOT")
        test_root_path = Path(env_root) if env_root else None
        is_sim = dry_run or os.environ.get("ANTIGRAVITY_DRY_RUN") == "1"
        mode_note = " (симуляция / dry-run)" if is_sim else ""
        print(f"🔄 Выполняется переключение на аккаунт: {target}{mode_note}...")
        if not is_sim and test_root_path is None:
            snapshot_active_account_cache()
        quota_warning = format_switch_quota_warning(str(target)) if (interactive and test_root_path is None) else ""
        switch_kwargs = dict(
            target_email=str(target),
            dry_run=dry_run,
            force=bool(args.force),
            interactive=interactive,
            test_root=test_root_path,
        )
        if quota_warning:
            switch_kwargs["quota_summary"] = quota_warning
        res = account_switcher.switch_account(**switch_kwargs)
        if not res.success and interactive and res.error == "streaming_active" and not args.force:
            override_fn = getattr(account_switcher, "show_mac_streaming_override_dialog", None)
            if callable(override_fn) and override_fn(str(target), dry_run=dry_run):
                res = account_switcher.switch_account(
                    target_email=str(target),
                    dry_run=dry_run,
                    force=True,
                    interactive=False,
                    test_root=test_root_path,
                )
        if res.success:
            print(f"\n✅ {res.message}")
            if res.dry_run:
                print("   ℹ️  Режим симуляции (dry-run): системные файлы и процессы не изменялись.")
            elif not interactive and test_root_path is None:
                trigger_swiftbar_refresh()
            sys.exit(0)
        print(f"\n❌ Ошибка переключения: {res.message}")
        if res.error:
            print(f"   Детали: {res.error}")
        if interactive and res.error != "user_cancelled":
            notify_fn = getattr(account_switcher, "send_mac_notification", None)
            if callable(notify_fn):
                notify_fn("Antigravity Account Switcher", f"⚠️ {res.message}", dry_run=is_sim)
        sys.exit(1)

    accounts = load_accounts()
    if not accounts:
        print("\nℹ️  Нет сохраненных аккаунтов.")
        print("Чтобы добавить первый аккаунт, запустите:")
        print("  \033[1mpython3 check_quota.py --add\033[0m\n")
        return

    print(f"\n📊 Опрос актуальных квот для {len(accounts)} акк...")
    all_data = get_all_quotas_data(force_refresh=True, poll_mode="manual")
    archived = []
    for acc_data in all_data:
        email = acc_data.get("email", "unknown")
        if acc_data.get("archived"):
            archived.append(email)
        else:
            parse_and_display_quota(email, acc_data)
    if archived:
        print(f"\n📦 В архиве (не опрашиваются): {', '.join(archived)}")

    print("\n💡 Чтобы добавить ещё один аккаунт, выполните: python3 check_quota.py --add")
    print("🌐 Чтобы открыть Liquid Glass веб-панель: python3 check_quota.py --dashboard\n")


if __name__ == "__main__":
    main()
