# -*- coding: utf-8 -*-
"""每日 K 线同步任务监督进程：工作进程被看门狗（单只拉取超时）强制退出后自动重启续跑

用法（透传 daily_sync_kline.py 的全部参数，在项目根目录执行）：
  python scripts/daily_sync_kline_supervisor.py --sleep 0.5 --batch-size 200 --pause 10 --watchdog-sec 480

- 工作进程正常结束（全部同步完成或达到 --limit）→ 监督进程退出
- 工作进程被看门狗杀死（退出码 86）→ 等待后自动重启（断点续传，进程状态全新）
- 连续重启次数越多，等待越久（10s 起步，每多一次 +10s，上限 60s）
"""
import io
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

BASE_DIR = Path(__file__).resolve().parent
ROOT = BASE_DIR.parent
LOG_FILE = ROOT / "logs" / "_daily_sync_kline.log"
LOG_FILE.parent.mkdir(exist_ok=True)
WATCHDOG_EXIT = 86


def log(msg: str):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] [supervisor] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main():
    args = sys.argv[1:]
    restart_count = 0
    while True:
        cmd = [sys.executable, str(BASE_DIR / "daily_sync_kline.py")] + args
        log(f"启动工作进程（连续重启 {restart_count} 次）: {' '.join(cmd)}")
        proc = subprocess.run(cmd, cwd=str(ROOT))
        code = proc.returncode
        if code != WATCHDOG_EXIT:
            log(f"工作进程结束（code={code}），监督进程退出")
            return
        restart_count += 1
        wait = min(10 + restart_count * 10, 60)
        log(f"工作进程被看门狗强制退出（code={WATCHDOG_EXIT}），{wait}s 后重启续跑...")
        time.sleep(wait)


if __name__ == "__main__":
    main()
