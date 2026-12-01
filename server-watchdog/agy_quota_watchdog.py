#!/usr/bin/env python3
"""
Unified Quota Watchdog (Antigravity CLI + OpenAI Codex CLI)
Checks Antigravity CLI (`agy`) and OpenAI Codex (`wham/usage`) quotas periodically.
Sends targeted or combined Telegram alerts when remaining quota drops <= 20% or <= 5%.
"""
from __future__ import annotations

import base64
import html
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

ENV_PATH = os.environ.get("AGY_ENV_PATH", os.path.expanduser("~/.env"))
STATE_FILE = os.environ.get("AGY_STATE_FILE", os.path.expanduser("~/.agy_quota_state.json"))
AGY_BIN = shutil.which("agy") or "/usr/local/bin/agy"
ALERT_THRESHOLD = 0.20  # 20%
CRITICAL_THRESHOLD = 0.05  # 5%

DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 2081
DEFAULT_PROXY_URL = f"http://{DEFAULT_PROXY_HOST}:{DEFAULT_PROXY_PORT}"

CHATGPT_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)
SESSION_WINDOW_SECONDS = 5 * 60 * 60
WEEKLY_WINDOW_SECONDS = 7 * 24 * 60 * 60


def _load_env_map(env_path: str | None = None) -> dict[str, str]:
    path = env_path or ENV_PATH
    values: dict[str, str] = {}
    if not path or not os.path.exists(path):
        return values
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            values[key] = val
    return values


def load_telegram_config() -> tuple[str | None, str | None, str | None]:
    env_map = _load_env_map()
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or env_map.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or env_map.get("TELEGRAM_CHAT_ID")
    thread_id = os.environ.get("TELEGRAM_THREAD_ID") or env_map.get("TELEGRAM_THREAD_ID")
    return token, chat_id, thread_id


def detect_proxy_url() -> str | None:
    """Return configured proxy or auto-detect local Xray HTTP CONNECT port."""
    env_map = _load_env_map()
    explicit = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or env_map.get("HTTPS_PROXY")
        or env_map.get("HTTP_PROXY")
    )
    if explicit:
        return explicit.strip()
    try:
        with socket.create_connection((DEFAULT_PROXY_HOST, DEFAULT_PROXY_PORT), timeout=0.2):
            return DEFAULT_PROXY_URL
    except OSError:
        return None


def _urlopen_with_proxy(req: urllib.request.Request, *, timeout: int = 15, proxy_url: str | None = None):
    """Execute HTTP request via proxy if available, falling back to direct on proxy transport error."""
    proxy = proxy_url if proxy_url is not None else detect_proxy_url()
    if not proxy:
        return urllib.request.urlopen(req, timeout=timeout)

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    try:
        return opener.open(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, OSError):
        return urllib.request.urlopen(req, timeout=timeout)


def _decode_jwt_payload(token: str | None) -> dict[str, Any]:
    if not token or not isinstance(token, str) or "." not in token:
        return {}
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    try:
        payload_b64 = parts[1]
        payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
        raw = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8", "ignore"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def get_account_name() -> str:
    env_map = _load_env_map()
    explicit = os.environ.get("AGY_ACCOUNT_NAME") or env_map.get("AGY_ACCOUNT_NAME")
    if explicit:
        return explicit

    candidate_files = [
        "/root/.gemini/antigravity-cli/antigravity-oauth-token",
        "/root/.gemini/jetski-standalone-oauth-token",
        "/root/.gemini/oauth_creds.json",
        os.path.expanduser("~/.gemini/antigravity-cli/antigravity-oauth-token"),
        os.path.expanduser("~/.gemini/jetski-standalone-oauth-token"),
    ]

    for p in candidate_files:
        if not os.path.exists(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            for key in ("id_token", "idToken"):
                payload = _decode_jwt_payload(data.get(key))
                if payload.get("email"):
                    return str(payload["email"])
            if data.get("email"):
                return str(data["email"])
        except Exception:
            pass

    return "Antigravity CLI (Remote Server)"


def send_telegram_message(token: str | None, chat_id: str | None, thread_id: str | None, text: str) -> bool:
    if not token or not chat_id:
        print("[Error] Missing Telegram token or chat_id", file=sys.stderr)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if thread_id:
        try:
            payload["message_thread_id"] = int(thread_id)
        except ValueError:
            pass

    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "QuotaWatchdog/2.0"},
            method="POST",
        )
        with _urlopen_with_proxy(req, timeout=15) as response:
            res_body = response.read().decode("utf-8")
            res_json = json.loads(res_body)
            return bool(res_json.get("ok", False))
    except Exception as e:
        print(f"[Error] Failed to send Telegram message: {e}", file=sys.stderr)
        return False


def format_duration(seconds: float) -> str:
    if seconds <= 0:
        return "сейчас"
    total_mins = int(seconds // 60)
    days = total_mins // (24 * 60)
    hours = (total_mins % (24 * 60)) // 60
    minutes = total_mins % 60
    parts = []
    if days > 0:
        parts.append(f"{days} д")
    if hours > 0:
        parts.append(f"{hours} ч")
    if (minutes > 0 and days == 0) or (days == 0 and hours == 0):
        parts.append(f"{minutes} мин")
    return " ".join(parts)


def _format_reset_iso(reset_str: str, now: datetime) -> str:
    if not reset_str:
        return "неизвестно"
    try:
        reset_dt = datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
        return format_duration((reset_dt - now).total_seconds())
    except Exception:
        return reset_str


def _format_reset_epoch(reset_at: Any, now: datetime) -> tuple[str, str]:
    if reset_at is None:
        return "", "неизвестно"
    try:
        reset_dt = datetime.fromtimestamp(float(reset_at), tz=timezone.utc)
        return reset_dt.isoformat().replace("+00:00", "Z"), format_duration((reset_dt - now).total_seconds())
    except Exception:
        return str(reset_at), "неизвестно"


def get_quota_data() -> list[dict[str, Any]] | None:
    env = os.environ.copy()
    if not env.get("HOME"):
        env["HOME"] = os.path.expanduser("~")
    proxy = detect_proxy_url()
    if proxy:
        env.setdefault("HTTP_PROXY", proxy)
        env.setdefault("HTTPS_PROXY", proxy)

    try:
        proc = subprocess.run(
            [AGY_BIN, "-p", "/usage", "--output-format", "json"],
            capture_output=True,
            text=True,
            timeout=45,
            env=env,
        )
        if proc.returncode != 0:
            print(f"[Error] agy command failed: {proc.stderr}", file=sys.stderr)
            return None

        raw = json.loads(proc.stdout)
        return raw.get("command", {}).get("data", {}).get("groups", [])
    except Exception as e:
        print(f"[Error] Failed to get quota from agy: {e}", file=sys.stderr)
        return None


def parse_buckets(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parsed = []
    now = datetime.now(timezone.utc)
    for grp in groups:
        grp_name = grp.get("name", "Unknown Group")
        for bucket in grp.get("buckets", []):
            bid = bucket.get("id", "")
            name = bucket.get("name", "")
            rem = float(bucket.get("remaining_fraction", 1.0))
            reset_str = bucket.get("reset_time", "")
            parsed.append({
                "provider": "antigravity",
                "group": grp_name,
                "id": bid,
                "name": name,
                "remaining_fraction": rem,
                "remaining_pct": round(rem * 100, 1),
                "reset_time": reset_str,
                "time_left": _format_reset_iso(reset_str, now),
            })
    return parsed


def fetch_antigravity_quota() -> dict[str, Any]:
    account = get_account_name()
    groups = get_quota_data()
    if not groups:
        return {
            "provider": "antigravity",
            "title": "Antigravity",
            "account": account,
            "buckets": [],
            "error": "Could not fetch Antigravity quota via agy -p /usage",
            "error_kind": "transient",
        }
    return {
        "provider": "antigravity",
        "title": "Antigravity",
        "account": account,
        "buckets": parse_buckets(groups),
        "error": None,
        "error_kind": None,
    }


def _codex_auth_path() -> str:
    codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    return os.path.join(codex_home, "auth.json")


def _extract_codex_identity(auth_data: dict[str, Any]) -> tuple[str | None, str | None, str, str | None]:
    """Read-only extraction of access_token, account_id, display account label, and plan."""
    tokens = auth_data.get("tokens")
    if not isinstance(tokens, dict):
        tokens = {}

    access_token = tokens.get("access_token") or auth_data.get("access_token")
    account_id = tokens.get("account_id") or auth_data.get("account_id")
    claims = _decode_jwt_payload(tokens.get("id_token"))
    auth_claims = claims.get("https://api.openai.com/auth")
    if not isinstance(auth_claims, dict):
        auth_claims = {}

    if not account_id:
        account_id = auth_claims.get("chatgpt_account_id")

    email = claims.get("email") or auth_data.get("email")
    plan_type = auth_claims.get("chatgpt_plan_type")
    account_label = str(email or account_id or "Codex CLI (Remote Server)")
    return (
        str(access_token) if access_token else None,
        str(account_id) if account_id else None,
        account_label,
        str(plan_type) if plan_type else None,
    )


def _is_session_window(window: dict[str, Any] | None) -> bool:
    return isinstance(window, dict) and window.get("limit_window_seconds") == SESSION_WINDOW_SECONDS


def _is_weekly_window(window: dict[str, Any] | None) -> bool:
    return isinstance(window, dict) and window.get("limit_window_seconds") == WEEKLY_WINDOW_SECONDS


def normalize_codex_rate_limits(
    rate_limit: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Match Lampese/codex-switcher extract_rate_limits semantics for 5h vs weekly windows."""
    if not isinstance(rate_limit, dict):
        return None, None
    primary = rate_limit.get("primary_window")
    secondary = rate_limit.get("secondary_window")
    if primary is not None and secondary is None and _is_weekly_window(primary):
        return None, primary
    if primary is None and secondary is not None and _is_session_window(secondary):
        return secondary, None
    if _is_weekly_window(primary) and _is_session_window(secondary):
        return secondary, primary
    return primary, secondary


def parse_codex_usage_payload(payload: dict[str, Any], *, now: datetime | None = None) -> list[dict[str, Any]]:
    now_dt = now or datetime.now(timezone.utc)
    plan_type = payload.get("plan_type")
    group_label = f"Codex ({plan_type})" if plan_type else "Codex"
    session_win, weekly_win = normalize_codex_rate_limits(payload.get("rate_limit"))

    buckets: list[dict[str, Any]] = []
    specs = (
        ("codex-5h", "Five Hour Limit Remaining", session_win),
        ("codex-weekly", "Weekly Limit Remaining", weekly_win),
    )
    for bid, default_name, win in specs:
        if not isinstance(win, dict) or win.get("used_percent") is None:
            continue
        used_pct = float(win["used_percent"])
        rem_fraction = max(0.0, min(1.0, (100.0 - used_pct) / 100.0))
        reset_iso, time_left = _format_reset_epoch(win.get("reset_at"), now_dt)
        buckets.append({
            "provider": "codex",
            "group": group_label,
            "id": bid,
            "name": default_name,
            "remaining_fraction": rem_fraction,
            "remaining_pct": round(rem_fraction * 100.0, 1),
            "reset_time": reset_iso,
            "time_left": time_left,
        })
    return buckets


def _build_codex_headers(access_token: str, account_id: str | None) -> dict[str, str]:
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com",
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
    }
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


def fetch_codex_quota() -> dict[str, Any]:
    """Fetch Codex subscription quota strictly read-only from ~/.codex/auth.json + wham/usage."""
    auth_path = _codex_auth_path()
    base = {
        "provider": "codex",
        "title": "Codex",
        "account": "Codex CLI",
        "buckets": [],
        "error": None,
        "error_kind": None,
    }
    if not os.path.exists(auth_path):
        base["error"] = f"Codex auth file not found: {auth_path}"
        base["error_kind"] = "missing_auth"
        return base

    try:
        with open(auth_path, "r", encoding="utf-8") as f:
            auth_data = json.load(f)
    except Exception as e:
        base["error"] = f"Failed to read {auth_path}: {e}"
        base["error_kind"] = "transient"
        return base

    if auth_data.get("OPENAI_API_KEY") and not auth_data.get("tokens"):
        base["error"] = "Codex uses OPENAI_API_KEY; subscription quota is unavailable"
        base["error_kind"] = "api_key"
        return base

    access_token, account_id, account_label, _ = _extract_codex_identity(auth_data)
    base["account"] = account_label
    if not access_token:
        base["error"] = "Access token missing in Codex auth.json"
        base["error_kind"] = "unauthorized"
        return base

    req = urllib.request.Request(
        CHATGPT_USAGE_URL,
        headers=_build_codex_headers(access_token, account_id),
        method="GET",
    )
    try:
        with _urlopen_with_proxy(req, timeout=15) as resp:
            raw_payload = json.loads(resp.read().decode("utf-8"))
        buckets = parse_codex_usage_payload(raw_payload)
        if not buckets:
            base["error"] = "Codex wham/usage returned no rate_limit windows"
            base["error_kind"] = "transient"
            return base
        base["buckets"] = buckets
        return base
    except urllib.error.HTTPError as e:
        if e.code == 401:
            base["error"] = "Codex OAuth access_token expired (HTTP 401); run codex login or a codex turn"
            base["error_kind"] = "unauthorized"
        elif e.code == 403:
            base["error"] = "Codex wham/usage returned HTTP 403 Forbidden (Cloudflare / permissions)"
            base["error_kind"] = "cloudflare"
        else:
            base["error"] = f"Codex wham/usage HTTP error {e.code}"
            base["error_kind"] = "transient"
        return base
    except Exception as e:
        base["error"] = f"Failed to fetch Codex usage: {e}"
        base["error_kind"] = "transient"
        return base


def _default_provider_state() -> dict[str, bool]:
    return {"alert_active": False, "critical_alerted": False, "error_alerted": False}


def load_state(state_path: str | None = None) -> dict[str, Any]:
    path = state_path or STATE_FILE
    state: dict[str, Any] = {
        "antigravity": _default_provider_state(),
        "codex": _default_provider_state(),
        "last_check": None,
    }
    if not os.path.exists(path):
        return state
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return state
        # Migrate legacy flat state -> antigravity
        if "alert_active" in raw and "antigravity" not in raw:
            state["antigravity"]["alert_active"] = bool(raw.get("alert_active", False))
            state["antigravity"]["critical_alerted"] = bool(raw.get("critical_alerted", False))
        for key in ("antigravity", "codex"):
            if isinstance(raw.get(key), dict):
                for flag in ("alert_active", "critical_alerted", "error_alerted"):
                    state[key][flag] = bool(raw[key].get(flag, False))
        state["last_check"] = raw.get("last_check")
    except Exception:
        pass
    return state


def save_state(state: dict[str, Any], state_path: str | None = None) -> None:
    path = state_path or STATE_FILE
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[Warning] Failed to save state: {e}", file=sys.stderr)


def render_progress_bar(pct: float, width: int = 8) -> str:
    filled = int(round(width * (pct / 100.0)))
    filled = max(0, min(width, filled))
    return "█" * filled + "░" * (width - filled)


def _format_provider_block_html(result: dict[str, Any], buckets: list[dict[str, Any]]) -> list[str]:
    title = html.escape(result["title"])
    account = html.escape(result["account"])
    lines = [f"<b>{title}</b> — <code>{account}</code>"]
    for b in buckets:
        bar = render_progress_bar(b["remaining_pct"], 8)
        grp = html.escape(str(b["group"]))
        name = html.escape(str(b["name"]))
        tleft = html.escape(str(b["time_left"]))
        lines.append(
            f"• <b>{grp} ({name})</b>:\n"
            f"  Осталось: <b>{b['remaining_pct']}%</b> <code>[{bar}]</code> | Сброс: <b>{tleft}</b>"
        )
    return lines


def evaluate_providers(
    results: list[dict[str, Any]],
    state: dict[str, Any],
) -> tuple[list[str], dict[str, Any]]:
    """Evaluate provider quotas against thresholds and build targeted or combined Telegram messages."""
    next_state = json.loads(json.dumps(state))
    next_state["last_check"] = datetime.now(timezone.utc).isoformat()

    depleted_events: list[tuple[dict[str, Any], list[dict[str, Any]], bool]] = []
    recovery_events: list[dict[str, Any]] = []
    error_messages: list[str] = []

    for res in results:
        key = res["provider"]
        pstate = next_state.setdefault(key, _default_provider_state())
        buckets = res.get("buckets") or []

        if not buckets:
            err = res.get("error")
            if err:
                print(f"[Warning] {res['title']}: {err}", file=sys.stderr)
            if res.get("error_kind") == "unauthorized" and not pstate.get("error_alerted", False):
                error_messages.append(
                    f"⚠️ <b>Ошибка авторизации {html.escape(res['title'])}</b>\n"
                    f"👤 <b>Аккаунт:</b> <code>{html.escape(res['account'])}</code>\n"
                    f"<code>{html.escape(str(err))}</code>"
                )
                pstate["error_alerted"] = True
            continue

        pstate["error_alerted"] = False
        depleted = [b for b in buckets if b["remaining_fraction"] <= ALERT_THRESHOLD]
        critical = [b for b in buckets if b["remaining_fraction"] <= CRITICAL_THRESHOLD]

        if depleted:
            is_critical = len(critical) > 0
            should_send = (not pstate.get("alert_active", False)) or (
                is_critical and not pstate.get("critical_alerted", False)
            )
            if should_send:
                depleted_events.append((res, depleted, is_critical))
            pstate["alert_active"] = True
            if is_critical:
                pstate["critical_alerted"] = True
        elif pstate.get("alert_active", False):
            recovery_events.append(res)
            pstate["alert_active"] = False
            pstate["critical_alerted"] = False

    messages: list[str] = []

    if depleted_events:
        any_critical = any(is_crit for _, _, is_crit in depleted_events)
        names = " + ".join(res["title"] for res, _, _ in depleted_events)
        header = (
            f"🚨 <b>КРИТИЧЕСКИЙ ЛИМИТ ({html.escape(names)})</b>"
            if any_critical
            else f"⚠️ <b>Предупреждение о лимитах ({html.escape(names)})</b>"
        )
        msg_lines = [header, ""]
        for idx, (res, dep_buckets, _) in enumerate(depleted_events):
            if idx > 0:
                msg_lines.append("")
            msg_lines.extend(_format_provider_block_html(res, dep_buckets))
        msg_lines.append("\n<i>Рекомендуется снизить нагрузку или проверить fallback до сброса лимита.</i>")
        messages.append("\n".join(msg_lines))

    if recovery_events:
        names = " + ".join(res["title"] for res in recovery_events)
        msg_lines = [
            f"✅ <b>Лимиты восстановлены ({html.escape(names)})</b>",
            "",
            "Все отслеживаемые окна вернулись в рабочую зону (&gt;20%):\n",
        ]
        for idx, res in enumerate(recovery_events):
            if idx > 0:
                msg_lines.append("")
            msg_lines.extend(_format_provider_block_html(res, res["buckets"]))
        msg_lines.append("\n<i>Можно продолжать выполнение задач.</i>")
        messages.append("\n".join(msg_lines))

    messages.extend(error_messages)
    return messages, next_state


def print_status(results: list[dict[str, Any]]) -> None:
    print("\n📊 Unified Quota Watchdog Status")
    print("=" * 55)
    for res in results:
        print(f"🔹 {res['title']} | Аккаунт: {res['account']}")
        if res.get("error"):
            print(f"   ⚠️ {res['error']}")
            continue
        for b in res["buckets"]:
            bar = render_progress_bar(b["remaining_pct"], 10)
            print(f"   • {b['group']} - {b['name']}:")
            print(f"     [{bar}] {b['remaining_pct']}% | Сброс: {b['time_left']}")
    print("=" * 55)


def build_test_alert_message(results: list[dict[str, Any]]) -> str:
    msg_lines = [
        "🧪 <b>Тест Quota Watchdog (Antigravity + Codex)</b>",
        "",
        "Скрипт мониторинга успешно подключен. Текущие лимиты на сервере:",
        "",
    ]
    for idx, res in enumerate(results):
        if idx > 0:
            msg_lines.append("")
        if res.get("buckets"):
            msg_lines.extend(_format_provider_block_html(res, res["buckets"]))
        else:
            msg_lines.append(
                f"<b>{html.escape(res['title'])}</b> — <code>{html.escape(res['account'])}</code>\n"
                f"• ⚠️ {html.escape(str(res.get('error') or 'Нет данных'))}"
            )
    msg_lines.append("\n<i>Проверка настроена по таймеру каждые 2 часа (пороги ≤20% и ≤5%).</i>")
    return "\n".join(msg_lines)


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "--check"
    token, chat_id, thread_id = load_telegram_config()

    results = [fetch_antigravity_quota(), fetch_codex_quota()]
    has_any_buckets = any(bool(r.get("buckets")) for r in results)

    if mode == "--status":
        print_status(results)
        if not has_any_buckets:
            sys.exit(1)
        return

    if mode == "--test-alert":
        print("Отправка тестового сообщения в Telegram (Antigravity + Codex)...")
        test_msg = build_test_alert_message(results)
        ok = send_telegram_message(token, chat_id, thread_id, test_msg)
        if ok:
            print("✅ Тестовое сообщение успешно отправлено в Telegram!")
        else:
            print("❌ Ошибка отправки тестового сообщения.")
            sys.exit(1)
        return

    if not has_any_buckets:
        print("[Error] Could not fetch quota data from either Antigravity or Codex.", file=sys.stderr)
        sys.exit(1)

    state = load_state()
    messages, next_state = evaluate_providers(results, state)

    all_sent = True
    for text in messages:
        if not send_telegram_message(token, chat_id, thread_id, text):
            all_sent = False

    if messages and not all_sent:
        print("[Error] One or more Telegram notifications failed; state not advanced.", file=sys.stderr)
        sys.exit(1)

    save_state(next_state)


if __name__ == "__main__":
    main()
