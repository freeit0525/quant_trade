# -*- coding: utf-8 -*-
"""每日增量同步全库股票最新交易日 K 线（历史已补齐，每天只拉新缺口）

用法（建议收盘后运行，如每天 17:30，在项目根目录执行）：
  python scripts/daily_sync_kline.py [--sleep 0.5] [--batch-size 200] [--pause 10]
                                     [--watchdog-sec 480] [--force-today] [--limit 100]

原理：
- 遍历 daily_kline 中所有有数据的股票，对每只调用 fetch_stock(use_db=True)：
  先查库中最大日期，只拉尾部缺失缺口（新交易日）入库，幂等、断点续传；
  中断随时重跑，已更新的自动跳过。历史缺口（如有）也会顺带补齐。
- 收盘后运行最准：增量逻辑在"库中已有当天数据"时不再重拉当天，
  盘中跑得到的是快照；盘中想强制刷新当天数据用 --force-today。
- 非交易日自动跳过：源无新增数据返回空，按成功处理，不记失败。
- 失败不中断：单只失败记录到失败清单，继续下一只，重跑自动重试。
- 看门狗（--watchdog-sec）：单只拉取超时强制退出进程（code=86），
  配合 daily_sync_kline_supervisor.py 自动重启续跑，防止整夜零进度。
- 日志与进度文件统一写入项目根目录 logs/。
"""
import argparse
import io
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from data.fetcher import DataFetcher

LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = str(LOG_DIR / "_daily_sync_kline.log")
FAILED_FILE = str(LOG_DIR / "_daily_sync_failed.json")
PROGRESS_FILE = str(LOG_DIR / "_daily_sync_progress.json")

fetcher = DataFetcher()  # 默认源（akshare/东财优先，自动回退）

# ===== 看门狗：单只拉取超时强制退出（供 supervisor 识别重启）=====
WATCHDOG_EXIT = 86
_watchdog_deadline: float | None = None
_watchdog_lock = threading.Lock()


def arm_watchdog(timeout_sec: float):
    """为当前拉取设置超时截止时间"""
    global _watchdog_deadline
    with _watchdog_lock:
        _watchdog_deadline = time.time() + timeout_sec


def disarm_watchdog():
    global _watchdog_deadline
    with _watchdog_lock:
        _watchdog_deadline = None


def _watchdog_loop(timeout_sec: float):
    """后台巡检：超过截止时间仍未完成 → 强制退出进程，防止整夜卡死"""
    while True:
        with _watchdog_lock:
            dl = _watchdog_deadline
        if dl is not None and time.time() > dl:
            log(f"看门狗触发：单只拉取超过 {timeout_sec:.0f}s，进程强制退出（code={WATCHDOG_EXIT}）")
            os._exit(WATCHDOG_EXIT)
        time.sleep(5)


def log(msg: str):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: str, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def get_all_kline_symbols() -> list[str]:
    """库中所有已有 K 线的股票"""
    from database.db import db_cursor

    with db_cursor() as cur:
        cur.execute("SELECT DISTINCT symbol FROM market_data.daily_kline ORDER BY symbol")
        return [r[0] for r in cur.fetchall()]


def sync_one(symbol: str, today: str, force_today: bool, retries: int,
             retry_delay: float, watchdog_sec: float) -> tuple[bool, str]:
    """增量同步单只股票 K 线到今天。返回 (成功?, 说明)。

    正常增量：fetch_stock(use_db=True) 只拉缺失缺口，幂等；
    force_today：强制重拉当天覆盖（盘中快照刷新）。
    """
    last_err = ""
    for attempt in range(retries + 1):
        if attempt > 0:
            wait = retry_delay * (2 ** (attempt - 1))
            log(f"    重试 {symbol} 第 {attempt}/{retries} 次（等待 {wait:.0f}s）")
            time.sleep(wait)
        try:
            arm_watchdog(watchdog_sec)
            try:
                if force_today:
                    df = fetcher.refresh_today(symbol)
                    n = 0 if df is None else len(df)
                    return (True, "刷新当天无数据（非交易日）") if n == 0 else (True, f"刷新当天 {n} 条")
                df = fetcher.fetch_stock(symbol, "19900101", today, use_db=True)
            finally:
                disarm_watchdog()
            n = 0 if df is None else len(df)
            if n > 0 and "date" in df.columns:
                return True, f"同步 {n} 条（最新 {df['date'].max().date()}）"
            return True, "无新增（库中已最新，或非交易日）"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
    return False, f"重试{retries}次仍失败: {last_err}"


def main():
    ap = argparse.ArgumentParser(description="每日增量同步全库股票最新交易日 K 线")
    ap.add_argument("--sleep", type=float, default=0.5, help="每只请求后 sleep 秒（默认0.5，防接口风控）")
    ap.add_argument("--batch-size", type=int, default=200, help="每批股票数（默认200）")
    ap.add_argument("--pause", type=int, default=10, help="批间暂停秒数（默认10）")
    ap.add_argument("--limit", type=int, default=0, help="本次最多处理股票数（调试用，0=全部）")
    ap.add_argument("--retries", type=int, default=2, help="单只失败自动重试次数（默认2，指数退避）")
    ap.add_argument("--retry-delay", type=float, default=5.0, help="首次重试等待秒数（默认5，之后翻倍）")
    ap.add_argument("--watchdog-sec", type=float, default=480.0,
                    help="看门狗：单只拉取超过该秒数强制退出进程（code=86，默认480=8分钟；0=关闭）")
    ap.add_argument("--force-today", action="store_true",
                    help="强制重拉当天并覆盖（盘中刷新快照用；收盘后日常同步不需要）")
    args = ap.parse_args()

    if args.watchdog_sec > 0:
        threading.Thread(target=_watchdog_loop, args=(args.watchdog_sec,), daemon=True).start()
        log(f"看门狗已启动（单只拉取超过 {args.watchdog_sec:.0f}s 强制退出，code={WATCHDOG_EXIT}）")

    today = datetime.now().strftime("%Y%m%d")
    log("=" * 60)
    log(f"开始每日增量同步（today={today}, sleep={args.sleep}s, force_today={args.force_today}）")

    symbols = get_all_kline_symbols()
    total = len(symbols)
    log(f"库中共 {total} 只有 K 线的股票")
    if total == 0:
        log("无需同步，退出")
        return

    failed = load_json(FAILED_FILE, [])
    batches = [symbols[i:i + args.batch_size] for i in range(0, total, args.batch_size)]
    log(f"共 {len(batches)} 批")

    n_done = 0
    n_ok = 0
    n_fail = 0
    for bi, batch in enumerate(batches, 1):
        log(f"---- 第 {bi}/{len(batches)} 批（本批 {len(batch)} 只） ----")
        for sym in batch:
            if args.limit and n_done >= args.limit:
                log(f"达到 --limit {args.limit}，停止")
                save_json(FAILED_FILE, failed)
                return
            ok, msg = sync_one(sym, today, args.force_today, args.retries, args.retry_delay, args.watchdog_sec)
            n_done += 1
            if ok:
                n_ok += 1
                log(f"OK   [{n_done}/{total}] {sym}: {msg}")
            else:
                n_fail += 1
                failed.append({"symbol": sym, "msg": msg, "time": str(datetime.now())})
                log(f"FAIL [{n_done}/{total}] {sym}: {msg}")
            time.sleep(args.sleep)
        save_json(FAILED_FILE, failed)
        log(f"---- 本批完成，累计 {n_done}/{total}（成功 {n_ok}，失败 {n_fail}）----")
        if bi < len(batches):
            log(f"批间暂停 {args.pause} 秒...")
            time.sleep(args.pause)

    save_json(FAILED_FILE, failed)
    save_json(PROGRESS_FILE, {"date": today, "total": total, "ok": n_ok, "failed": n_fail,
                              "time": str(datetime.now())})
    log("=" * 60)
    log(f"本次结束: 成功 {n_ok}, 失败 {n_fail}（失败清单见 {FAILED_FILE}，重跑自动重试）")


if __name__ == "__main__":
    main()
