"""
Sub2API push client — imports token_data and triggers account refresh.
"""
import time
from datetime import datetime, timezone
from typing import Dict, List, Tuple

from curl_cffi import requests as cffi_requests


class Sub2APIPusher:
    def __init__(
        self, *,
        api_url: str,
        api_key: str,
        concurrency: int = 10,
        load_factor: int = 10,
        priority: int = 1,
        rate_multiplier: float = 1.0,
        group_ids: List[int] = None,
        enable_ws: bool = True,
    ):
        self.api_url = api_url.rstrip("/")
        self.headers = {"Content-Type": "application/json", "x-api-key": api_key}
        self.concurrency    = concurrency
        self.load_factor    = load_factor
        self.priority       = priority
        self.rate_multiplier = rate_multiplier
        self.group_ids      = group_ids or []
        self.enable_ws      = enable_ws

    def _extra(self) -> dict:
        e = {"load_factor": self.load_factor}
        if self.enable_ws:
            e["openai_oauth_responses_websockets_v2_enabled"] = True
            e["openai_oauth_responses_websockets_v2_mode"]    = "passthrough"
        return e

    def push(self, token_data: Dict) -> Tuple[bool, str]:
        """Push one token_data dict to sub2api via bundle import."""
        url = f"{self.api_url}/api/v1/admin/accounts/data"
        account = {
            "name":     str(token_data.get("email", "unknown"))[:64],
            "platform": "openai",
            "type":     "oauth",
            "credentials": {
                "access_token":        token_data.get("access_token", ""),
                "chatgpt_account_id":  token_data.get("account_id", ""),
                "client_id":           token_data.get("client_id", "app_EMoamEEZ73f0CkXaXp7hrann"),
                "expires_at":          int(time.time() + 864000),
                "expires_in":          863999,
                "model_mapping": {
                    "gpt-5.2":        "gpt-5.2",
                    "gpt-5.3-codex":  "gpt-5.3-codex",
                    "gpt-5.4":        "gpt-5.4",
                    "gpt-5.4-mini":   "gpt-5.4-mini",
                },
                "organization_id": token_data.get("workspace_id", ""),
                "refresh_token":   token_data.get("refresh_token", ""),
            },
            "extra":          self._extra(),
            "concurrency":    self.concurrency,
            "priority":       self.priority,
            "rate_multiplier": self.rate_multiplier,
            "auto_pause_on_expired": True,
        }
        if self.group_ids:
            account["group_ids"] = self.group_ids

        payload = {
            "data": {
                "type":        "sub2api-data",
                "version":     1,
                "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "proxies":     [],
                "accounts":    [account],
            },
            "skip_default_group_bind": not bool(self.group_ids),
        }

        try:
            hdrs = {**self.headers, "Idempotency-Key": f"import-{int(time.time())}"}
            resp = cffi_requests.post(
                url, json=payload, headers=hdrs,
                timeout=30, impersonate="chrome110", proxies=None,
            )
            if resp.status_code in (200, 201):
                self._refresh_by_name(account["name"])
                return True, "导入成功"
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            return False, str(e)

    def _refresh_by_name(self, name: str) -> None:
        """Find account by name and trigger sub2api refresh."""
        try:
            resp = cffi_requests.get(
                f"{self.api_url}/api/v1/admin/accounts",
                headers=self.headers,
                params={"page": 1, "page_size": 50},
                timeout=15, impersonate="chrome110",
            )
            if resp.status_code != 200:
                return
            for item in resp.json().get("data", {}).get("items", []):
                if item.get("name") == name:
                    aid = str(item.get("id", ""))
                    for path in [
                        f"/api/v1/admin/accounts/{aid}/refresh",
                        f"/api/v1/admin/openai/accounts/{aid}/refresh",
                    ]:
                        try:
                            cffi_requests.post(
                                f"{self.api_url}{path}", json={},
                                headers=self.headers, timeout=30,
                                impersonate="chrome110", proxies=None,
                            )
                        except Exception:
                            pass
                    break
        except Exception:
            pass
