"""
TokenHarbor HTTP Client — pure requests, no browser needed.
Handles signup, email verification, login, API key creation,
and free-tier activation with Capsolver Turnstile integration.

Key features:
- Auto-extracts deployment IDs and server action hashes from page
- Cookie-based authentication for API endpoints
- Proxy support for IP rotation
- Disposable email via local temp-mail API
- Config from config.toml
"""

from __future__ import annotations

import html
import json
import random
import re
import time
import threading
import uuid
import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

import requests

from tools.tokenharbor import config
from tools.tokenharbor.capsolver import solve_turnstile

BASE_URL = config.BASE_URL
TURNSTILE_SITEKEY = config.TURNSTILE_SITEKEY

_BODY_LIMIT = 400
_ERROR_KEYS = ("error", "message", "detail", "description", "digest")
_RATE_MARKERS = ("a bit fast", "too many sign", "rate limit", "too fast", "try again in")
_NETWORK_BLOCK = "from this network"

# Exact notice the web UI shows in the "Enable free models?" consent modal.
# TokenHarbor validates this text on POST /api/me/privacy.
FREE_MODEL_CONSENT_TEXT = (
    "DeepSeek V4 Flash, MiMo V2.6 Flash, MiMo V2.5 and DeepSeek V4.1 Flash are "
    "currently available through explicit free routes. Token Harbor may keep the "
    "requests and responses you send through free models and use them for service "
    "diagnostics, safety, optimization, and to evaluate and improve models and "
    "products. Your consent also covers free models we add later. Our staff may "
    "read free-route conversations and may use third-party AI tools to help "
    "analyze them, and the providers that serve free models may use them under "
    "their own terms, including to train their own models. We do not train models "
    "on them ourselves. We also use the free-route content you share to infer "
    "broad interest categories, only to choose which Token Harbor offers and "
    "promotions we show you on our own website and apps; we do not give them to "
    "advertisers or other third parties. Token Harbor does not use paid-route "
    "prompts or responses to train models, and does not store them, apart from a "
    "cache of up to five minutes and short excerpts kept when an automated safety "
    "check flags a request. The providers that serve your request process them "
    "under their own terms.\n\n"
    "Turn on free models to start using them. You can turn this off anytime. "
    "Turning this off stops future free-route collection and new interest-category "
    "processing, and disables free models; your existing interest summary stops "
    "being used within 20 days, and data already collected while it was on may be "
    "retained."
)


def _network_blocked(message) -> bool:
    lowered = str(message or "").lower()
    return _NETWORK_BLOCK in lowered or "too many sign-ups" in lowered


# Serialise outgoing requests: a 3s gap avoids the API's burst limiter even
# when several accounts run in parallel.
_REQUEST_GATE_LOCK = threading.Lock()
_LAST_REQUEST_AT = [0.0]


def _pace_request() -> None:
    interval = max(0.0, config.REQUEST_INTERVAL)
    if interval <= 0:
        return
    with _REQUEST_GATE_LOCK:
        wait = (_LAST_REQUEST_AT[0] + interval) - time.time()
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST_AT[0] = time.time()


def _api_message(data: dict) -> str:
    """Extract an error message from flat or nested API error payloads."""
    for key in ("error", "message", "detail"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for inner in ("message", "error", "detail"):
                nested = value.get(inner)
                if isinstance(nested, str) and nested.strip():
                    return nested.strip()
    return ""


def _is_api_rate_limit(result) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("status") == 429:
        return True
    code = str(result.get("api_code") or "").lower()
    message = str(result.get("error") or "").lower()
    return "rate_limit" in code or "rate limit reached" in message


def _needs_reload(result) -> bool:
    text = str(result.get("error") or result.get("api_code") or "") if isinstance(result, dict) else str(result)
    return "reload_and_retry" in text.lower()


def _api_retry_delay(result) -> Optional[float]:
    """Read 'You can send your next request in 8 s' from a 429 response."""
    text = str(result.get("error") or result.get("message") or "") if isinstance(result, dict) else str(result)
    match = re.search(
        r"(?:next request in|retry in|try again in|wait)\s+"
        r"(\d+(?:\.\d+)?)\s*(ms|s|sec|seconds?|m|min|minutes?)\b",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    amount, unit = float(match.group(1)), match.group(2).lower()
    if unit == "ms":
        return max(0.0, amount / 1000)
    if unit.startswith("m"):
        return amount * 60
    return amount


def _snippet(value) -> str:
    """One-line, bounded text for logs and error messages."""
    return re.sub(r"\s+", " ", str(value or "").strip())[:_BODY_LIMIT]


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Parse Retry-After (delta-seconds or HTTP date) into seconds."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _error_result(
    status: Optional[int],
    message: Optional[str] = None,
    body: str = "",
    retry_after: Optional[float] = None,
    raw: str = "",
) -> dict:
    """Uniform failure shape: HTTP status + real message + raw snippet."""
    parts = []
    if status is not None:
        parts.append(f"HTTP {status}")
    detail = _snippet(message)
    if not detail:
        detail = _snippet(body)
    if detail:
        parts.append(detail)
    return {
        "ok": False,
        "error": " · ".join(parts) or "Request failed",
        "status": status,
        "body": _snippet(body),
        "raw": raw or body,
        "retry_after": retry_after,
    }


def _find_error(data, keys: tuple[str, ...]) -> Optional[str]:
    """Find the first real error string in an RSC/JSON payload."""
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if isinstance(value, str) and value.strip() and not value.startswith("$"):
                return value.strip()
        for value in data.values():
            found = _find_error(value, keys)
            if found:
                return found
    elif isinstance(data, list):
        for value in data:
            found = _find_error(value, keys)
            if found:
                return found
    return None


def _action_error(text: str, status: int = 200) -> Optional[str]:
    """Extract a server-action error from a Next.js RSC/JSON response."""
    # Success payloads often carry a harmless "message" prop — only accept
    # error/digest there. Other keys are considered only on failure statuses.
    keys = _ERROR_KEYS if status >= 400 else ("error", "digest")
    for line in (text or "").strip().split("\n"):
        if ":" not in line:
            continue
        _, payload = line.split(":", 1)
        try:
            found = _find_error(json.loads(payload), keys)
        except (ValueError, json.JSONDecodeError):
            continue
        if found:
            return found
    try:
        return _find_error(json.loads(text), keys)
    except (ValueError, json.JSONDecodeError):
        return None


def _json_or_error(r: requests.Response) -> dict:
    """Parse a JSON endpoint response, preserving status/message on failure."""
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.ok and isinstance(data, dict):
        return data
    if isinstance(data, dict):
        message = _api_message(data)
        result = _error_result(r.status_code, message, r.text)
        error_value = data.get("error")
        code = data.get("code") or (
            error_value.get("code") if isinstance(error_value, dict) else None
        )
        if code:
            result["api_code"] = str(code)
        result["message"] = message
        return result
    return _error_result(r.status_code, None, r.text)


def _jittered_user_agent(base: str) -> str:
    """Vary the Chrome major version per client so parallel signups do not
    share an identical User-Agent string (cheap anti-fingerprint win)."""
    m = re.search(r"Chrome/(\d+)", base)
    if not m:
        return base
    major = int(m.group(1)) + random.randint(-4, 3)
    return re.sub(r"Chrome/\d+", f"Chrome/{major}", base)


class TokenHarborClient:
    """Automate TokenHarbor signup, verification, API key creation."""

    def __init__(self, capsolver_key: Optional[str] = None, proxy: Optional[str] = None) -> None:
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": _jittered_user_agent(config.USER_AGENT),
            "Origin": BASE_URL,
        })
        self._capsolver_key: Optional[str] = capsolver_key or config.CAPSOLVER_API_KEY
        self._proxy: Optional[str] = proxy
        self._proxies: Optional[dict] = {"http": proxy, "https": proxy} if proxy else None

        # Cached deployment info
        self._deployment_id: Optional[str] = None
        self._signup_action_hash: Optional[str] = None
        self._signin_action_hash: Optional[str] = None

        # State
        self._fingerprint: str = str(uuid.uuid4())
        self._timezone: str = config.TIMEZONE
        self._access_token: Optional[str] = None
        self._turnstile_session = None  # kept-open Camoufox window, if any

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _get(self, url: str, **kwargs) -> requests.Response:
        _pace_request()
        if self._proxies:
            kwargs.setdefault("proxies", self._proxies)
        return self.session.get(url, **kwargs)

    def _post(self, url: str, **kwargs) -> requests.Response:
        _pace_request()
        if self._proxies:
            kwargs.setdefault("proxies", self._proxies)
        return self.session.post(url, **kwargs)

    # ------------------------------------------------------------------
    # Deployment info extraction
    # ------------------------------------------------------------------

    def _extract_deployment_id(self, response) -> Optional[str]:
        """Extract dpl_ from Link header or data-dpl-id attribute."""
        link = response.headers.get("Link", "")
        for m in re.findall(r"dpl_[a-zA-Z0-9]+", link):
            return m
        for m in re.findall(r'data-dpl-id="(dpl_[a-zA-Z0-9]+)"', response.text):
            return m
        for m in re.findall(r"dpl_[a-zA-Z0-9]+", response.text):
            return m
        return None

    def _extract_action_hash(self, html: str) -> Optional[str]:
        for m in re.findall(r"[a-f0-9]{40,50}", html):
            return m
        return None

    def _ensure_deployment_info(self) -> str:
        """Fetch and cache deployment ID + action hashes."""
        if self._deployment_id and self._signup_action_hash and self._signin_action_hash:
            return self._deployment_id

        r = self._get(f"{BASE_URL}/login?mode=signup", timeout=15)
        dpl = self._extract_deployment_id(r)
        if dpl:
            self._deployment_id = dpl
        else:
            self._deployment_id = "dpl_unknown"
        h = self._extract_action_hash(r.text)
        if h:
            self._signup_action_hash = h

        r = self._get(f"{BASE_URL}/login", timeout=15)
        h = self._extract_action_hash(r.text)
        if h:
            self._signin_action_hash = h

        return self._deployment_id

    # ------------------------------------------------------------------
    # Turnstile
    # ------------------------------------------------------------------

    def _solve_turnstile(
        self,
        page_url: str,
        timeout: Optional[float] = None,
        keep_open: bool = False,
        use_proxy: Optional[bool] = None,
    ) -> Optional[str]:
        """
        Solve Turnstile via the configured solver (Capsolver or Camoufox).

        With ``keep_open`` the Camoufox solver returns a SolveSession (browser
        still open) instead of a bare token; the token is stored on the client
        so a failed signup can display the raw response in that window.
        """
        result = solve_turnstile(
            page_url=page_url,
            sitekey=TURNSTILE_SITEKEY,
            api_key=self._capsolver_key,
            timeout=timeout,
            proxy=self._proxy,
            keep_open=keep_open,
            use_proxy=use_proxy,
        )
        if hasattr(result, "token") and hasattr(result, "show_response"):
            self._turnstile_session = result
            return result.token
        self._turnstile_session = None
        return result

    # ------------------------------------------------------------------
    # Signup precheck (TokenHarbor anti-abuse gate)
    # ------------------------------------------------------------------

    def _fetch_precheck_token(self) -> Optional[str]:
        """
        Get a fresh signup-precheck token for this device fingerprint.

        The web app calls ``GET /api/auth/signup-precheck?fp=...`` on page load
        and submits the token as ``precheck_token``. Without it, signups from a
        proxy network get "Too many sign-ups from this network" immediately.
        """
        try:
            r = self._get(
                f"{BASE_URL}/api/auth/signup-precheck",
                params={"fp": self._fingerprint},
                headers={"Accept": "application/json", "Origin": BASE_URL},
                timeout=20,
            )
            if not r.ok:
                return None
            data = r.json()
            token = data.get("token") if isinstance(data, dict) else None
            return token if isinstance(token, str) and token else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Next.js Server Action helpers
    # ------------------------------------------------------------------

    def _generate_action_key(self) -> str:
        return "k" + uuid.uuid4().hex[:31]

    def _build_multipart_body(self, action_hash: str, fields: list[tuple[str, str]]) -> tuple[bytes, str]:
        """Build a Next.js Server Action multipart/form-data body."""
        boundary = "----WebKitFormBoundary" + uuid.uuid4().hex[:16]
        action_key = self._generate_action_key()
        sep = f"--{boundary}"
        # Next.js form-encoded Server Action args are prefixed with "_1_" (the
        # leading underscore is required — without it the server drops the
        # bound fields and replies "Email and password are required.").
        p = "_1_"

        parts: list[str] = []
        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}$ACTION_REF_1"\r\n\r\n\r\n')
        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}$ACTION_1:0"\r\n\r\n{{"id":"{action_hash}","bound":"$@1"}}\r\n')
        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}$ACTION_1:1"\r\n\r\n["$undefined"]\r\n')
        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}$ACTION_KEY"\r\n\r\n{action_key}\r\n')
        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}device_fingerprint"\r\n\r\n{self._fingerprint}\r\n')
        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}timezone"\r\n\r\n{self._timezone}\r\n')
        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}next"\r\n\r\n\r\n')

        for name, value in fields:
            parts.append(f'{sep}\r\nContent-Disposition: form-data; name="{p}{name}"\r\n\r\n{value}\r\n')

        parts.append(f'{sep}\r\nContent-Disposition: form-data; name="0"\r\n\r\n["$undefined","$K1"]\r\n')
        parts.append(f'{sep}--\r\n')

        return "".join(parts).encode("utf-8"), boundary

    def _call_server_action(self, action_hash: str, fields: list[tuple[str, str]], mode: str = "signup") -> dict:
        """Call a Next.js Server Action. Returns {'ok': bool, 'error': str}."""
        body, boundary = self._build_multipart_body(action_hash, fields)
        dpl = self._ensure_deployment_info()

        r = self._post(
            f"{BASE_URL}/login?mode={mode}",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "next-action": action_hash,
                "next-router-state-tree": (
                    "%5B%22%22%2C%7B%22children%22%3A%5B%22login%22%2C%7B%22children%22%3A%5B"
                    "%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%2C0%5D%7D%2Cnull%2Cnull%2C0%5D%7D"
                    "%2Cnull%2Cnull%2C20%5D"
                ),
                "Accept": "text/x-component",
                "Referer": f"{BASE_URL}/login?mode={mode}",
                "x-deployment-id": dpl,
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            },
            data=body,
            timeout=60,
        )

        retry_after = _parse_retry_after(r.headers.get("Retry-After"))
        # RSC payloads carry errors inside flight lines (e.g. 1:{"error":"..."}).
        message = _action_error(r.text, r.status_code)
        if not message:
            # Some throttles reply 200 with plain text instead of an RSC error.
            body = _snippet(r.text).lower()
            if any(marker in body for marker in _RATE_MARKERS):
                message = _snippet(r.text)
        if message:
            return _error_result(r.status_code, message, r.text, retry_after, raw=r.text)

        # Success indicators: 303 redirect, auth cookies, or 200 with no error
        if r.status_code in (200, 303):
            return {"ok": True, "status": r.status_code}
        return _error_result(r.status_code, None, r.text, retry_after, raw=r.text)

    def _json_request(self, method: str, url: str, **kwargs) -> dict:
        """JSON endpoint with paced requests and 429 retry using server delay."""
        attempts = max(1, config.RATE_API_RETRY_ATTEMPTS)
        result: dict = {"ok": False, "error": "Request failed"}
        for attempt in range(1, attempts + 1):
            send = self._get if method.upper() == "GET" else self._post
            result = _json_or_error(send(url, **kwargs))
            if _needs_reload(result) and attempt < attempts:
                # Server asked for a fresh page/session before retrying.
                self._ensure_deployment_info()
                time.sleep(max(1.0, config.RATE_API_RETRY_FALLBACK))
                continue
            if not _is_api_rate_limit(result) or attempt == attempts:
                return result
            wait = _api_retry_delay(result) or max(
                0.0, config.RATE_API_RETRY_FALLBACK
            )
            time.sleep(wait)
        return result

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def signup(self, email: str, password: str) -> dict:
        """Register a new account."""
        self._fingerprint = str(uuid.uuid4())
        self._ensure_deployment_info()

        # Only Camoufox has a browser window to keep open; Capsolver has none.
        use_camoufox = not (config.CAPSOLVER_ENABLED and self._capsolver_key)
        keep_open = use_camoufox and config.CAMOUFOX_INSPECT_ON_RATE_LIMIT
        turnstile_token = self._solve_turnstile(
            f"{BASE_URL}/login?mode=signup",
            keep_open=keep_open,
            # Solve and submit from the same exit IP; a token solved on the
            # host IP but used via proxy looks like replay and gets throttled.
            use_proxy=bool(self._proxy),
        )
        if not turnstile_token:
            return {"ok": False, "error": "Turnstile solve failed"}

        precheck = self._fetch_precheck_token()
        fields = [
            ("cf-turnstile-response", turnstile_token),
            ("precheck_token", precheck or ""),
            ("email", email),
            ("password", password),
            ("invite_code", ""),
        ]
        result = self._call_server_action(
            self._signup_action_hash, fields, mode="signup"
        )
        if not result.get("ok") and _network_blocked(result.get("error")):
            # Mirror the web app: on this exact error it refreshes the precheck
            # token and retries once with the same fingerprint + session.
            fresh = self._fetch_precheck_token()
            if fresh and fresh != precheck:
                fields = [
                    (name, fresh if name == "precheck_token" else value)
                    for name, value in fields
                ]
                result = self._call_server_action(
                    self._signup_action_hash, fields, mode="signup"
                )
        if not result.get("ok") and self._turnstile_session is not None:
            # Show the real server-action response in the still-open browser,
            # then close it after the configured inspection window.
            self._turnstile_session.show_response(result)
            self._turnstile_session.close()
            self._turnstile_session = None
        return result

    def verify_email(self, url_or_token: str) -> dict:
        """Verify email via verification link. Returns status + message."""
        url = url_or_token if url_or_token.startswith("http") else f"{BASE_URL}/verify-email?token={url_or_token}"
        r = self._get(url, allow_redirects=True, timeout=30)
        if "verify=success" in r.url or "success" in r.url.lower():
            return {"ok": True, "status": r.status_code, "url": r.url}
        return _error_result(r.status_code, None, r.text)

    def login(self, email: str, password: str) -> dict:
        """Login and store auth cookies. Sign-in needs no Turnstile token."""
        self._ensure_deployment_info()

        # TokenHarbor only renders Turnstile on the signup form. Launching
        # Camoufox here is wasted work and can hit Playwright's sync/async loop
        # conflict right after a kept-open signup browser.
        fields = [("email", email), ("password", password)]
        result = self._call_server_action(self._signin_action_hash, fields, mode="signin")
        if result.get("ok"):
            self._access_token = self._extract_access_token()
        return result

    def _extract_access_token(self) -> Optional[str]:
        """Extract access token from Supabase chunked cookies."""
        chunked: dict[str, str] = {}
        for cookie in self.session.cookies:
            if cookie.name.startswith("sb-auth-auth-token."):
                idx = cookie.name.split(".")[-1]
                chunked[idx] = cookie.value
        if not chunked:
            return None
        combined = "".join(chunked[k] for k in sorted(chunked.keys()))
        if combined.startswith("base64-"):
            combined = combined[7:]
        rem = len(combined) % 4
        if rem:
            combined += "=" * (4 - rem)
        try:
            return json.loads(base64.b64decode(combined).decode()).get("access_token")
        except Exception:
            return None

    def create_api_key(self, label: str = "auto-cli") -> dict:
        """Create a new API key. Returns full response including plaintext."""
        return self._json_request(
            "POST",
            f"{BASE_URL}/api/keys",
            headers={"Content-Type": "application/json", "Origin": BASE_URL},
            json={"label": label},
            cookies=self.session.cookies,
            timeout=30,
        )

    def list_api_keys(self):
        """List all API keys (error dict on failure)."""
        data = self._json_request(
            "GET",
            f"{BASE_URL}/api/keys",
            headers={"Content-Type": "application/json", "Origin": BASE_URL},
            cookies=self.session.cookies,
            timeout=30,
        )
        if "error" in data:
            return data
        return data.get("keys", [])

    def _scrape_consent_text(self) -> Optional[str]:
        """Read the current notice text from the dashboard, if shown there."""
        try:
            r = self._get(f"{BASE_URL}/dashboard", timeout=30)
            picked: list[str] = []
            for block in re.findall(r"<p[^>]*>(.*?)</p>", r.text, re.S):
                text = html.unescape(re.sub(r"<[^>]+>", "", block)).strip()
                if "free routes" in text or "Turn on free models" in text:
                    picked.append(text)
            if len(picked) >= 2:
                return "\n\n".join(picked[:2])
        except Exception:
            pass
        return None

    def enable_free_models(self) -> dict:
        """Accept the free-model notice with the exact web-app payload."""
        status = self.get_privacy_status()
        if (
            status.get("ok")
            and status.get("free_models_enabled")
            and status.get("consent_version") == status.get("required_consent_version")
        ):
            return status

        payload = {
            "free_models_enabled": True,
            "shown_text": FREE_MODEL_CONSENT_TEXT,
            "screen": "consent_modal",
            "path": "/dashboard",
        }
        options = {
            "headers": {"Content-Type": "application/json", "Origin": BASE_URL},
            "cookies": self.session.cookies,
            "timeout": 30,
        }
        url = f"{BASE_URL}/api/me/privacy"
        result = self._json_request("POST", url, json=payload, **options)
        if not result.get("ok") and "reload_and_retry" in str(result.get("error") or ""):
            # The notice text can change; try the live copy from the dashboard.
            scraped = self._scrape_consent_text()
            if scraped and scraped != FREE_MODEL_CONSENT_TEXT:
                payload["shown_text"] = scraped
                result = self._json_request("POST", url, json=payload, **options)
        return result

    def get_free_tier_status(self) -> dict:
        return self._json_request(
            "GET",
            f"{BASE_URL}/api/me/free-tier",
            headers={"Content-Type": "application/json", "Origin": BASE_URL},
            cookies=self.session.cookies,
            timeout=30,
        )

    def get_privacy_status(self) -> dict:
        return self._json_request(
            "GET",
            f"{BASE_URL}/api/me/privacy",
            headers={"Content-Type": "application/json", "Origin": BASE_URL},
            cookies=self.session.cookies,
            timeout=30,
        )

    def chat(self, api_key: str, model: str, message: str) -> dict:
        """Test API key with a chat completion."""
        return self._json_request(
            "POST",
            f"{BASE_URL}/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model, "messages": [{"role": "user", "content": message}], "max_tokens": 50},
            timeout=30,
        )