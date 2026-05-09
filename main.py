"""
入口：
  python main.py           # 立即执行一轮（CLI 模式）
  python main.py --server  # 启动 Web 服务（含定时任务）
"""
import argparse
import sys

import yaml


def load_cfg():
    with open("config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main():
    parser = argparse.ArgumentParser(description="Codex Auth Token Fetcher")
    parser.add_argument("--server", action="store_true", help="启动 Web 服务模式")
    args = parser.parse_args()

    if args.server:
        # Web 服务模式
        import uvicorn
        cfg = load_cfg()
        srv = cfg.get("server", {})
        print(f"[START] Web 服务启动: http://{srv.get('host','0.0.0.0')}:{srv.get('port',8888)}")
        uvicorn.run(
            "server:app",
            host    = srv.get("host", "0.0.0.0"),
            port    = srv.get("port", 8888),
            reload  = False,
        )
    else:
        # CLI 一次性执行
        from worker import Worker
        cfg    = load_cfg()
        worker = Worker(cfg)
        result = worker.run_once()
        code   = 0 if result["fail"] == 0 else 1
        sys.exit(code)


if __name__ == "__main__":
    main()
