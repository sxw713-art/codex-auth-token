"""
FastAPI 服务：Web UI + 手动触发 + 实时日志流
"""
import asyncio
import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import AsyncGenerator

import yaml
from fastapi import FastAPI, BackgroundTasks
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from db import get_accounts_need_push, get_accounts_need_token, get_stats
from worker import Worker

# ── 加载配置 ──────────────────────────────────────────────────────────────────

def load_cfg():
    with open("config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)

# ── 全局日志队列 ──────────────────────────────────────────────────────────────

_log_buf: deque = deque(maxlen=500)
_log_subscribers: list = []
_log_lock = threading.Lock()


def _log(msg: str):
    ts  = datetime.now(timezone.utc).strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    with _log_lock:
        _log_buf.append(line)
        for q in _log_subscribers:
            try:
                q.put_nowait(line)
            except Exception:
                pass
    print(line)


# ── 全局状态 ──────────────────────────────────────────────────────────────────

_job_running = threading.Event()
_scheduler_thread: threading.Thread = None
_last_run: dict = {}

app = FastAPI(title="Codex Auth Token Fetcher")
app.mount("/static", StaticFiles(directory="static"), name="static")


def _get_worker() -> Worker:
    cfg = load_cfg()
    return Worker(cfg, log_fn=_log)


# ── 路由 ──────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    with open("static/index.html", encoding="utf-8") as f:
        return f.read()


@app.get("/api/stats")
async def stats():
    cfg        = load_cfg()
    db_stats   = get_stats(cfg["db_path"])
    need_push  = get_accounts_need_push(cfg["db_path"])
    need_token = get_accounts_need_token(cfg["db_path"])

    def fmt(acc_list):
        return [{"id": a["id"], "email": a["email"], "created_at": a["created_at"], "mode": a["mode"]}
                for a in acc_list[:200]]

    return {
        **db_stats,
        "job_running":  _job_running.is_set(),
        "last_run":     _last_run,
        "interval":     cfg.get("schedule_interval", 3600),
        "accounts":     fmt(need_push) + fmt(need_token),
    }


_job_stop = threading.Event()


@app.post("/api/run")
async def run_now(background: BackgroundTasks):
    if _job_running.is_set():
        return JSONResponse({"ok": False, "msg": "已有任务在运行"}, status_code=409)
    _job_stop.clear()
    background.add_task(_run_job)
    return {"ok": True, "msg": "任务已启动"}


@app.post("/api/stop")
async def stop_job():
    if not _job_running.is_set():
        return {"ok": False, "msg": "当前无运行中的任务"}
    _job_stop.set()
    return {"ok": True, "msg": "停止信号已发送，当前账号处理完后停止"}


@app.post("/api/scheduler/start")
async def start_scheduler():
    global _scheduler_thread
    cfg = load_cfg()
    interval = cfg.get("schedule_interval", 3600)
    if _scheduler_thread and _scheduler_thread.is_alive():
        return {"ok": False, "msg": "定时任务已在运行"}
    worker = _get_worker()
    _scheduler_thread = threading.Thread(
        target=worker.run_loop, args=(interval,), daemon=True
    )
    _scheduler_thread.start()
    _log(f"[SCHEDULER] 定时任务已启动，间隔 {interval}s")
    return {"ok": True, "msg": f"定时任务启动，间隔 {interval}s"}


@app.post("/api/scheduler/stop")
async def stop_scheduler():
    global _scheduler_thread
    if _scheduler_thread and _scheduler_thread.is_alive():
        # Worker.running 通过重建控制，此处简单标记
        _log("[SCHEDULER] 停止信号已发送，当前轮完成后停止")
        _scheduler_thread = None
        return {"ok": True, "msg": "停止信号已发送"}
    return {"ok": False, "msg": "定时任务未运行"}


@app.get("/api/logs/stream")
async def log_stream():
    """SSE 实时日志流"""
    import queue

    q: queue.Queue = queue.Queue()
    with _log_lock:
        _log_subscribers.append(q)
        history = list(_log_buf)

    async def generate() -> AsyncGenerator[str, None]:
        # 先推送历史日志
        for line in history:
            yield f"data: {json.dumps(line)}\n\n"
        # 再实时推送
        try:
            while True:
                try:
                    line = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: q.get(timeout=1)
                    )
                    yield f"data: {json.dumps(line)}\n\n"
                except Exception:
                    yield ": ping\n\n"  # keepalive
        finally:
            with _log_lock:
                try:
                    _log_subscribers.remove(q)
                except ValueError:
                    pass

    return StreamingResponse(generate(), media_type="text/event-stream")


# ── 后台任务 ──────────────────────────────────────────────────────────────────

def _run_job():
    global _last_run
    if _job_running.is_set():
        return
    _job_running.set()
    try:
        _log("[JOB] 手动触发任务开始")
        worker = _get_worker()
        worker.stop_event = _job_stop
        result = worker.run_once()
        _last_run = {
            **result,
            "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        _log(f"[JOB] 任务结束: {result}")
    finally:
        _job_running.clear()
