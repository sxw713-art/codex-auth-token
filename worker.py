"""
核心工作循环，处理两类账号：
  1. need_push：有 token 未推 → 直接推 sub2api
  2. need_token：无 token 注册成功 → 重新登录 → 推 sub2api
"""
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Optional

from auth.oauth import password_login_flow
from db import get_accounts_need_push, get_accounts_need_token, mark_pushed
from push.sub2api import Sub2APIPusher


class Worker:
    def __init__(self, cfg: dict, log_fn: Optional[Callable] = None):
        self.cfg        = cfg
        self.db_path    = cfg["db_path"]
        self._log       = log_fn or print
        self.running    = False
        self.stop_event = None  # 外部注入 threading.Event，用于提前中止

        sub = cfg["sub2api"]
        self.pusher = Sub2APIPusher(
            api_url         = sub["api_url"],
            api_key         = sub["api_key"],
            concurrency     = sub.get("concurrency", 10),
            load_factor     = sub.get("load_factor", 10),
            priority        = sub.get("priority", 1),
            rate_multiplier = sub.get("rate_multiplier", 1.0),
            group_ids       = sub.get("group_ids") or [],
            enable_ws       = sub.get("enable_ws", True),
        )

        proxy = cfg.get("proxy", "")
        self.proxies = {"http": proxy, "https": proxy} if proxy else None

    def log(self, msg: str):
        self._log(msg)

    def run_once(self) -> dict:
        need_push  = get_accounts_need_push(self.db_path)
        need_token = get_accounts_need_token(self.db_path)

        self.log(
            f"[START] 有 token 未推: {len(need_push)} 个  |  "
            f"无 token 待登录: {len(need_token)} 个"
        )

        if not need_push and not need_token:
            self.log("[INFO] 暂无需要处理的账号")
            return {"push_ok": 0, "push_fail": 0, "login_ok": 0, "login_fail": 0}

        results = {"push_ok": 0, "push_fail": 0, "login_ok": 0, "login_fail": 0}
        workers  = self.cfg.get("workers", 3)

        all_accounts = need_push + need_token
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._process, acc): acc for acc in all_accounts}
            for fut in as_completed(futures):
                if self.stop_event and self.stop_event.is_set():
                    self.log("[STOP] 收到停止信号，取消剩余任务...")
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
                acc = futures[fut]
                try:
                    ok, mode = fut.result()
                    key = f"{mode}_{'ok' if ok else 'fail'}"
                    results[key] = results.get(key, 0) + 1
                except Exception as e:
                    self.log(f"[ERROR] {acc['email']} 异常: {e}")
                    mode = acc.get("mode", "push")
                    results[f"{mode}_fail"] = results.get(f"{mode}_fail", 0) + 1

        self.log(
            f"[DONE] 直推: 成功{results['push_ok']}/失败{results['push_fail']}  |  "
            f"登录: 成功{results['login_ok']}/失败{results['login_fail']}"
        )
        return results

    def _process(self, acc: dict):
        mode = acc.get("mode", "push")
        if mode == "push":
            return self._do_push(acc), "push"
        else:
            return self._do_login_and_push(acc), "login"

    def _do_push(self, acc: dict) -> bool:
        """场景1：有 token，直接推 sub2api。"""
        short = self._short(acc["email"])
        token_data = dict(acc["token_data"])
        token_data["email"] = acc["email"]

        self.log(f"[PUSH]  ({short}) 直接推送已有 token...")
        ok, msg = self.pusher.push(token_data)
        if ok:
            mark_pushed(self.db_path, acc["id"], token_data)
            self.log(f"[OK]    ({short}) 推送成功 ✓")
        else:
            self.log(f"[FAIL]  ({short}) 推送失败: {msg}")
        return ok

    def _do_login_and_push(self, acc: dict) -> bool:
        """场景2：无 token，重新登录获取后推送。"""
        short    = self._short(acc["email"])
        password = acc.get("password", "")

        if not password:
            self.log(f"[SKIP]  ({short}) 无密码，跳过")
            return False

        self.log(f"[LOGIN] ({short}) 重新登录获取 token...")
        ok, token_data = password_login_flow(
            acc["email"], password,
            proxies     = self.proxies,
            max_retries = self.cfg.get("login_retries", 2),
        )
        if not ok:
            self.log(f"[FAIL]  ({short}) 登录失败: {token_data.get('error', '?')}")
            return False

        token_data["email"] = acc["email"]
        self.log(f"[OK]    ({short}) Token 获取成功，推送中...")

        push_ok, msg = self.pusher.push(token_data)
        if push_ok:
            mark_pushed(self.db_path, acc["id"], token_data)
            self.log(f"[PUSH]  ({short}) 推送成功 ✓")
        else:
            self.log(f"[FAIL]  ({short}) 推送失败: {msg}")
        return push_ok

    @staticmethod
    def _short(email: str) -> str:
        if "@" in email:
            name, domain = email.split("@", 1)
            return name[:4] + "***@" + domain
        return email[:8] + "***"

    def run_loop(self, interval_seconds: int):
        self.running = True
        self.log(f"[SCHEDULER] 定时任务启动，间隔 {interval_seconds}s")
        while self.running:
            try:
                self.run_once()
            except Exception as e:
                self.log(f"[ERROR] run_once 异常: {e}")
            self.log(f"[WAIT] 等待 {interval_seconds}s 后下一轮...")
            for _ in range(interval_seconds):
                if not self.running:
                    break
                time.sleep(1)
        self.log("[SCHEDULER] 已停止")

    def stop(self):
        self.running = False
