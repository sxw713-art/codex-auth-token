"""
OAuth PKCE token acquisition — two modes:

  Mode 1 (refresh_token_flow):
      refresh_token → POST /oauth/token → new access_token + refresh_token

  Mode 2 (password_login_flow):
      email + password → OAuth PKCE redirect chain → code → POST /oauth/token → tokens

Both return: (ok: bool, token_data: dict)

token_data keys:
    access_token, refresh_token, id_token, client_id,
    account_id, workspace_id, email, last_refresh, expired, type
"""
import os
import time
import uuid
import urllib.parse
from typing import Any, Dict, Tuple

from curl_cffi import requests

from .constants import AUTH_URL, TOKEN_URL, CLIENT_ID, DEFAULT_REDIRECT_URI, DEFAULT_SCOPE
from .pkce import random_state, pkce_verifier, sha256_b64url, parse_callback_url, jwt_claims_no_verify
from .sentinel import generate_sentinel

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
)


def _ssl_verify() -> bool:
    return os.getenv("OPENAI_SSL_VERIFY", "1").strip().lower() not in {"0", "false", "no"}


def _oai_headers(did: str, extra: dict = None) -> dict:
    h = {
        "accept": "application/json",
        "accept-language": "en-US,en;q=0.9",
        "user-agent": _UA,
        "sec-ch-ua": '"Google Chrome";v="110", "Chromium";v="110", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "oai-device-id": did,
    }
    if extra:
        h.update(extra)
    return h


def _post_retry(session, url, *, headers, json_body=None, proxies=None, timeout=30, retries=2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            return session.post(
                url, headers=headers, json=json_body,
                proxies=proxies, verify=_ssl_verify(),
                timeout=timeout, allow_redirects=True,
            )
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise last_err


def _follow_redirects(session, start_url, proxies=None, max_hops=12) -> Tuple[Any, str]:
    current = start_url
    resp = None
    for _ in range(max_hops):
        try:
            resp = session.get(
                current, allow_redirects=False,
                proxies=proxies, verify=_ssl_verify(), timeout=15,
            )
            if resp.status_code not in (301, 302, 303, 307, 308):
                return resp, current
            loc = resp.headers.get("Location", "")
            if not loc:
                return resp, current
            current = urllib.parse.urljoin(current, loc)
            if "code=" in current and "state=" in current:
                return None, current
        except Exception:
            return None, current
    return resp, current


def _extract_tokens(resp_json: dict, fallback_refresh: str = "") -> dict:
    now = int(time.time())
    expires_in = max(int(resp_json.get("expires_in", 3600)), 0)
    id_token = resp_json.get("id_token", "")
    claims = jwt_claims_no_verify(id_token)
    auth_info = claims.get("https://api.openai.com/auth", {}) or {}
    return {
        "access_token":  resp_json.get("access_token", ""),
        "refresh_token": resp_json.get("refresh_token", "") or fallback_refresh,
        "id_token":      id_token,
        "client_id":     CLIENT_ID,
        "account_id":    auth_info.get("chatgpt_account_id", ""),
        "workspace_id":  str(auth_info.get("workspace_id", "")),
        "last_refresh":  time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "expired":       time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + expires_in)),
        "type":          "codex",
    }


def _code_to_token(code: str, got_state: str, expected_state: str,
                   code_verifier: str, proxies=None) -> Tuple[bool, dict]:
    if got_state != expected_state:
        return False, {"error": f"state mismatch: {got_state!r} != {expected_state!r}"}
    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "grant_type":    "authorization_code",
                "client_id":     CLIENT_ID,
                "code":          code,
                "redirect_uri":  DEFAULT_REDIRECT_URI,
                "code_verifier": code_verifier,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            proxies=proxies, verify=_ssl_verify(), timeout=30, impersonate="chrome110",
        )
        if resp.status_code != 200:
            return False, {"error": f"code exchange HTTP {resp.status_code}: {resp.text[:300]}"}
        return True, _extract_tokens(resp.json())
    except Exception as e:
        return False, {"error": str(e)}


# ── Mode 1: Refresh Token ──────────────────────────────────────────────────────

def refresh_token_flow(refresh_token: str, *, email: str = "", proxies=None) -> Tuple[bool, dict]:
    """
    Use an existing refresh_token to silently obtain a fresh access_token.
    No browser interaction required.
    """
    if not refresh_token:
        return False, {"error": "refresh_token is empty"}
    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "client_id":     CLIENT_ID,
                "grant_type":    "refresh_token",
                "refresh_token": refresh_token,
                "redirect_uri":  DEFAULT_REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            proxies=proxies, verify=_ssl_verify(), timeout=30, impersonate="chrome110",
        )
        if resp.status_code != 200:
            return False, {"error": f"refresh HTTP {resp.status_code}: {resp.text[:300]}"}
        token_data = _extract_tokens(resp.json(), fallback_refresh=refresh_token)
        token_data["email"] = email
        return True, token_data
    except Exception as e:
        return False, {"error": str(e)}


# ── Mode 2: Password Login ─────────────────────────────────────────────────────

def password_login_flow(
    email: str,
    password: str,
    *,
    proxies=None,
    max_retries: int = 2,
) -> Tuple[bool, dict]:
    """
    Full OAuth PKCE flow with email + password.
    Silently logs in and exchanges the resulting code for Codex tokens.
    """
    last_err = {"error": "unknown"}
    for attempt in range(max_retries):
        try:
            ok, result = _password_login_once(email, password, proxies=proxies)
            if ok:
                result["email"] = email
                return True, result
            last_err = result
            print(f"[WARNING] ({email}) 第 {attempt+1}/{max_retries} 次失败: {result.get('error','?')}")
        except Exception as e:
            last_err = {"error": str(e)}
            print(f"[WARNING] ({email}) 第 {attempt+1}/{max_retries} 次异常: {e}")
        if attempt < max_retries - 1:
            time.sleep(3)
    return False, last_err


def _password_login_once(email: str, password: str, *, proxies=None) -> Tuple[bool, dict]:
    # 1. Build PKCE OAuth URL
    state        = random_state()
    code_verifier = pkce_verifier()
    auth_url = (
        f"{AUTH_URL}?"
        + urllib.parse.urlencode({
            "client_id":                  CLIENT_ID,
            "response_type":              "code",
            "redirect_uri":               DEFAULT_REDIRECT_URI,
            "scope":                      DEFAULT_SCOPE,
            "state":                      state,
            "code_challenge":             sha256_b64url(code_verifier),
            "code_challenge_method":      "S256",
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow":  "true",
        })
    )

    session = requests.Session(proxies=proxies, impersonate="chrome110")
    session.headers.update({"Connection": "close"})
    session.timeout = 30

    # 2. Follow OAuth URL — if session already authed, lands directly on callback
    resp, current_url = _follow_redirects(session, auth_url, proxies)
    if "code=" in current_url and "state=" in current_url:
        cb = parse_callback_url(current_url)
        return _code_to_token(cb["code"], cb["state"], state, code_verifier, proxies)

    did = session.cookies.get("oai-did") or str(uuid.uuid4())
    ctx = {"session_id": str(uuid.uuid4()), "time_origin": float(int(time.time() * 1000) - 50000)}

    # 3. Submit email
    s1 = generate_sentinel(did=did, flow="authorize_continue", user_agent=_UA, ctx=ctx)
    h1 = _oai_headers(did, {"Referer": current_url, "content-type": "application/json"})
    if s1:
        h1["openai-sentinel-token"] = s1
    email_resp = _post_retry(
        session, "https://auth.openai.com/api/accounts/authorize/continue",
        headers=h1, json_body={"username": {"value": email, "kind": "email"}}, proxies=proxies,
    )
    if email_resp.status_code != 200:
        return False, {"error": f"submit email HTTP {email_resp.status_code}: {email_resp.text[:200]}"}

    pwd_page_url = str(email_resp.json().get("continue_url", "")).strip()
    if not pwd_page_url:
        return False, {"error": "no continue_url after email submit"}

    _, current_url = _follow_redirects(session, pwd_page_url, proxies)

    # 4. Submit password
    s2 = generate_sentinel(did=did, flow="password_verify", user_agent=_UA, ctx=ctx)
    h2 = _oai_headers(did, {"Referer": current_url, "content-type": "application/json"})
    if s2:
        h2["openai-sentinel-token"] = s2
    pwd_resp = _post_retry(
        session, "https://auth.openai.com/api/accounts/password/verify",
        headers=h2, json_body={"password": password}, proxies=proxies,
    )
    if pwd_resp.status_code != 200:
        return False, {"error": f"password verify HTTP {pwd_resp.status_code}: {pwd_resp.text[:200]}"}

    next_url = str(pwd_resp.json().get("continue_url", "")).strip()
    _, current_url = _follow_redirects(session, next_url, proxies)

    # 5. Handle workspace/consent selection if needed
    if "/consent" in current_url or "/workspace" in current_url:
        sel = _post_retry(
            session, "https://auth.openai.com/api/accounts/workspace/select",
            headers=_oai_headers(did, {"Referer": current_url, "content-type": "application/json"}),
            json_body={}, proxies=proxies,
        )
        if sel.status_code == 200:
            next_url = str(sel.json().get("continue_url", "")).strip()
            _, current_url = _follow_redirects(session, next_url, proxies)

    if "code=" not in current_url:
        return False, {"error": f"OAuth code not found in final URL: {current_url[:300]}"}

    cb = parse_callback_url(current_url)
    if cb["error"]:
        return False, {"error": f"OAuth callback error: {cb['error']}: {cb['error_description']}"}

    return _code_to_token(cb["code"], cb["state"], state, code_verifier, proxies)
