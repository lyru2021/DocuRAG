"""在已验证的测试数据库上启动专用 Celery Worker，重复执行免费工程冒烟。"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from evaluation.demo.run_agent_tool_demo import require_test_database


def main():
    """只管理自己创建的 Worker、队列和目录；故障现场保留供恢复。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args()
    if args.runs < 1 or not 0 < args.timeout <= 120:
        parser.error("runs must be positive; timeout must be in (0, 120]")
    values = dotenv_values(".env.test")
    url = os.environ.get("TEST_DATABASE_URL") or values.get("TEST_DATABASE_URL")
    if not url or make_url(url).database != "docurag_test":
        parser.error("TEST_DATABASE_URL must target docurag_test")
    engine = create_engine(url, connect_args={"connect_timeout": 3})
    try:
        with Session(engine) as db:
            require_test_database(db)
    finally:
        engine.dispose()
    redis_url = os.environ.get("REDIS_URL") or values.get("REDIS_URL") or "redis://localhost:6379/0"
    from redis import Redis
    with Redis.from_url(redis_url, socket_connect_timeout=3, socket_timeout=3) as redis:
        redis.ping()
    directory = Path(tempfile.mkdtemp(prefix="docurag-smoke-"))
    queue = f"docurag-smoke-{uuid4().hex}"
    hostname = f"{queue}@localhost"
    env = dict(
        os.environ, DATABASE_URL=url, TEST_DATABASE_URL=url,
        ENV_FILE="/dev/null", APP_ENV="test", AUTH_ENABLED="false",
        LLM_PROVIDER="mock", REDIS_URL=redis_url, UPLOAD_DIR=str(directory),
        PGCONNECT_TIMEOUT="3",
        PGOPTIONS="-c statement_timeout=5000 -c lock_timeout=3000",
    )
    # 日志只放临时目录，不复制进仓库或输出可能含连接配置的 Worker banner。
    log_path = directory / "worker.log"
    success = False
    with log_path.open("w") as log:
        worker = subprocess.Popen([
            sys.executable, "-m", "celery", "-A",
            "app.worker.celery_app:celery_app", "worker", "--pool=solo",
            "--concurrency=1", "--without-gossip", "--without-mingle",
            "--loglevel=WARNING", "--queues", queue, "--hostname", hostname,
        ], env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            from celery import Celery
            control = Celery(broker=redis_url)
            control.conf.broker_connection_timeout = 3
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if worker.poll() is not None:
                    raise RuntimeError("Dedicated Worker exited during startup")
                replies = control.control.inspect(destination=[hostname], timeout=1).active_queues() or {}
                if any(item["name"] == queue for items in replies.values() for item in items):
                    break
                time.sleep(0.2)
            else:
                raise TimeoutError("Dedicated Worker startup timeout")
            for _ in range(args.runs):
                completed = subprocess.run([
                    sys.executable, "-m", "evaluation.demo.run_agent_tool_demo",
                    "--queue", queue, "--timeout", str(args.timeout),
                ], env=env, timeout=args.timeout + 30, check=False)
                if completed.returncode:
                    return completed.returncode
            success = True
            return 0
        finally:
            worker.terminate()
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
            if success:
                with control.connection() as connection:
                    connection.default_channel.queue_delete(queue=queue)
                log_path.unlink()
                directory.rmdir()
                print(json.dumps({
                    "passed": True, "runs": args.runs,
                    "worker_started": True, "provider": "mock",
                    "cleanup": "completed",
                }))
            else:
                print(json.dumps({
                    "passed": False, "worker_started": True,
                    "recovery_directory": str(directory), "queue": queue,
                }))


if __name__ == "__main__":
    raise SystemExit(main())
