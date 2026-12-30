"""本地回测服务 - 托管前端页面并提供数据API

浏览器回测(backtest.html / macd.html)通过本服务拉取股票数据：
拉取流程走 DataFetcher(use_db=True)，实现"查库→增量拉取→入库→返回"，
即浏览器拉数据的同时自动入库，重复拉取只增量更新。

启动方式：
    python server.py [--port 8000]
然后浏览器访问 http://127.0.0.1:8000/ （入口页）
（也支持直接双击打开 index.html，此时前端自动指向本服务地址）
"""

import argparse
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from data.fetcher import DataFetcher
from utils.logger import get_logger

logger = get_logger(__name__)

ROOT = Path(__file__).resolve().parent


def _json_default(obj):
    """json.dumps 兜底序列化：数据库返回的 Decimal 等类型转成可序列化类型"""
    import decimal

    if isinstance(obj, decimal.Decimal):
        return float(obj)
    if isinstance(obj, (set, tuple)):
        return list(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _sanitize(obj):
    """递归将 NaN/Infinity 等非有限浮点值转为 None，保证 JSON 合法（JSON 不允许 NaN）"""
    import math

    if isinstance(obj, float):
        return None if not math.isfinite(obj) else obj
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


def _stock_name(code: str) -> str:
    """从本地数据库 stock_info 表查询股票名称，查不到返回空串"""
    from database.db import db_cursor

    try:
        with db_cursor() as cur:
            cur.execute(
                "SELECT name FROM market_data.stock_info WHERE symbol = %s",
                (code,),
            )
            row = cur.fetchone()
        return row[0] if row else ""
    except Exception as e:
        logger.warning("查询股票名称失败 %s: %s", code, e)
        return ""


def _secid(code: str) -> str:
    """根据股票代码推断交易所 secid 前缀（sh=1, sz/bj=0）"""
    if code.startswith(("6", "9", "11")):
        return f"1.{code}"
    return f"0.{code}"


def _opt_float(x):
    """把可选数值参数转成 float，空/非法返回 None"""
    if x is None:
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


class QuantHandler(SimpleHTTPRequestHandler):
    """静态文件 + 数据API 处理器"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "web"), **kwargs)

    # ---------- 路由 ----------

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self.handle_api(parsed)
        else:
            super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self.handle_api_post(parsed)
        else:
            self._send_json({"error": "未知接口"}, 404)

    # ---------- API ----------

    def handle_api(self, parsed: urlparse):
        """分发 /api/* GET 请求"""
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if parsed.path == "/api/kline":
                self.api_kline(params)
            elif parsed.path == "/api/kline_db":
                self.api_kline_db(params)
            elif parsed.path == "/api/index_kline":
                self.api_index_kline(params)
            elif parsed.path == "/api/stock_list":
                self.api_stock_list(params)
            elif parsed.path == "/api/stock_catalog":
                self.api_stock_catalog(params)
            elif parsed.path == "/api/stock_info":
                self.api_stock_info(params)
            elif parsed.path == "/api/strategies":
                self.api_strategies(params)
            elif parsed.path == "/api/predictions":
                self.api_predictions(params)
            elif parsed.path == "/api/predictions/stats":
                self.api_predictions_stats(params)
            else:
                self._send_json({"error": "未知接口"}, 404)
        except Exception as e:
            logger.exception("API处理失败: %s", parsed.path)
            self._send_json({"error": str(e)}, 500)

    def handle_api_post(self, parsed: urlparse):
        """分发 /api/* POST 请求（策略保存/更新/删除）"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = {}
            if length > 0:
                body = json.loads(self.rfile.read(length).decode("utf-8")) or {}
            if parsed.path == "/api/strategy/delete":
                self.api_strategy_delete(body)
            elif parsed.path == "/api/backtest/result":
                self.api_backtest_result_save(body)
            elif parsed.path == "/api/predict/save":
                self.api_predict_save(body)
            else:
                self._send_json({"error": "未知接口"}, 404)
        except Exception as e:
            logger.exception("API处理失败: %s", parsed.path)
            self._send_json({"error": str(e)}, 500)

    def _parse_strategy_params(self, params):
        """兼容 DB 返回的 JSONB 字段：psycopg2 对 jsonb 默认返回 str，统一转成 dict"""
        import json as _json
        if isinstance(params, str):
            try:
                return _json.loads(params)
            except (ValueError, TypeError):
                return {}
        return params or {}

    def api_strategies(self, params: dict):
        """返回已保存的策略列表（策略表）"""
        from database.db import get_strategies

        strategies = get_strategies()
        data = []
        for s in strategies:
            row = {
                "id": s["id"],
                "strategy_name": s["strategy_name"],
                "strategy_type": s["strategy_type"],
                "params": self._parse_strategy_params(s["params"]),
                "description": s.get("description") or "",
                "is_active": s["is_active"],
                "created_at": s["created_at"].strftime("%Y-%m-%d %H:%M") if s.get("created_at") else "",
                "updated_at": s["updated_at"].strftime("%Y-%m-%d %H:%M") if s.get("updated_at") else "",
            }
            data.append(row)
        self._send_json({"data": data}, 200)

    def api_backtest_result_save(self, body: dict):
        """保存回测结果：{strategy_id?, strategy_name, symbol, start_date, end_date,
           initial_capital, final_capital, total_return, annual_return, max_drawdown,
           sharpe_ratio, win_rate?, total_trades?, trading_days?, total_commission?, params?}"""
        from database.db import save_backtest_result

        required = ["symbol", "start_date", "end_date"]
        for key in required:
            if not body.get(key):
                self._send_json({"error": f"缺少参数 {key}"}, 400)
                return
        strategy_id = body.get("strategy_id")
        try:
            strategy_id = int(strategy_id) if strategy_id else None
        except (TypeError, ValueError):
            strategy_id = None
        result_id = save_backtest_result(
            strategy_name=(body.get("strategy_name") or "未命名策略").strip(),
            symbol=str(body["symbol"]).strip(),
            start_date=str(body["start_date"]),
            end_date=str(body["end_date"]),
            initial_capital=float(body.get("initial_capital") or 0),
            final_capital=float(body.get("final_capital") or 0),
            total_return=float(body.get("total_return") or 0),
            annual_return=float(body.get("annual_return") or 0),
            max_drawdown=float(body.get("max_drawdown") or 0),
            sharpe_ratio=float(body.get("sharpe_ratio") or 0),
            win_rate=float(body.get("win_rate") or 0),
            total_trades=int(body.get("total_trades") or 0),
            trading_days=int(body.get("trading_days") or 0),
            total_commission=float(body.get("total_commission") or 0),
            strategy_id=strategy_id,
            params=body.get("params") or {},
        )
        self._send_json({"ok": True, "id": result_id, "message": "回测结果已保存"}, 200)

    def api_predict_save(self, body: dict):
        """保存买卖点预测结论

        请求: {symbol, name?, based_date, predict_date, action, action_code,
               score?, prob_up?, close?, support_price?, support2_price?,
               resistance_price?, resistance2_price?, stop_loss?, factors?, weights?}
        同一股票同一 based_date 重复保存会覆盖更新。
        """
        from database.db import save_prediction

        required = ["symbol", "based_date", "predict_date", "action", "action_code"]
        for key in required:
            if not body.get(key):
                self._send_json({"error": f"缺少参数 {key}"}, 400)
                return
        try:
            pred_id = save_prediction(
                symbol=str(body["symbol"]).strip(),
                name=(body.get("name") or "").strip() or None,
                based_date=str(body["based_date"]),
                predict_date=str(body["predict_date"]),
                action=str(body["action"]).strip(),
                action_code=str(body["action_code"]).strip(),
                score=_opt_float(body.get("score")),
                prob_up=_opt_float(body.get("prob_up")),
                close=_opt_float(body.get("close")),
                support_price=_opt_float(body.get("support_price")),
                support2_price=_opt_float(body.get("support2_price")),
                resistance_price=_opt_float(body.get("resistance_price")),
                resistance2_price=_opt_float(body.get("resistance2_price")),
                stop_loss=_opt_float(body.get("stop_loss")),
                factors=body.get("factors") or [],
                weights=body.get("weights") or {},
                trend=(body.get("trend") or "").strip() or None,
                trend_probs=body.get("trend_probs") or {},
                trend_strategy=body.get("trend_strategy") or None,
            )
        except Exception as e:
            logger.exception("保存预测结论失败: %s", e)
            self._send_json({"error": f"保存失败: {e}"}, 500)
            return
        self._send_json({"ok": True, "id": pred_id, "message": "预测结论已保存，次日自动复盘"}, 200)

    def _sync_pending_predictions(self):
        """对存在未复盘预测的股票做增量行情同步，保证次日复盘能取到实际收盘价。

        复盘依赖"预测日之后的首个交易日"行情：若该股K线未同步到最新，复盘会一直
        停留在"待复盘"。这里在读取预测记录前先补齐未复盘股票的尾部缺口（增量，
        只拉缺失日期），随后 get_predictions 内部的自动复盘即可生效。
        """
        try:
            from database.db import get_pending_prediction_symbols

            symbols = get_pending_prediction_symbols()
            if not symbols:
                return
            from data.fetcher import DataFetcher
            from datetime import datetime

            fetcher = DataFetcher()
            today = datetime.now().strftime("%Y%m%d")
            for sym in symbols:
                try:
                    fetcher.fetch_stock(sym, "19900101", today, use_db=True)
                except Exception as e:
                    logger.warning("同步 %s 行情失败（复盘暂缓）: %s", sym, e)
        except Exception as e:
            logger.warning("同步未复盘预测行情失败: %s", e)

    def api_predictions(self, params: dict):
        """获取预测记录列表（自动复盘未复盘记录）

        参数: symbol=股票代码(可选), limit=条数(默认100)
        返回: {data: [{id,symbol,name,based_date,predict_date,action,action_code,score,
                       prob_up,close,support_price,resistance_price,stop_loss,
                       review_date,actual_close,actual_pct,hit,factor...}]}
        """
        from database.db import get_predictions

        self._sync_pending_predictions()
        symbol = (params.get("symbol") or "").strip() or None
        limit = 100
        if params.get("limit"):
            try:
                limit = min(int(params["limit"]), 500)
            except (TypeError, ValueError):
                pass
        data = get_predictions(symbol=symbol, limit=limit)
        self._send_json({"data": data}, 200)

    def api_predictions_stats(self, params: dict):
        """预测记录汇总统计（自动复盘后计算命中率/因子有效性/策略建议）"""
        from database.db import get_prediction_stats

        self._sync_pending_predictions()
        self._send_json(get_prediction_stats(), 200)

    def api_strategy_delete(self, body: dict):
        """删除策略：{id}"""
        from database.db import delete_strategy

        try:
            strategy_id = int(body.get("id"))
        except (TypeError, ValueError):
            self._send_json({"error": "缺少或无效参数 id"}, 400)
            return
        delete_strategy(strategy_id)
        self._send_json({"ok": True, "message": "策略已删除"}, 200)

    def api_kline(self, params: dict):
        """拉取个股日线数据（查库→增量拉取→入库→返回）

        参数: code=股票代码, beg=开始日期YYYYMMDD, end=结束日期YYYYMMDD
        返回: { data: [{date,open,close,high,low,volume,amount,turnover,...}], stock: {code,name} }
        """
        code = (params.get("code") or "").strip()
        beg = (params.get("beg") or "").strip()
        end = (params.get("end") or "").strip()
        if not (code and beg and end):
            self._send_json({"error": "缺少参数 code/beg/end"}, 400)
            return

        logger.info("API /api/kline: code=%s beg=%s end=%s", code, beg, end)
        fetcher = DataFetcher()
        try:
            df = fetcher.fetch_stock(code, beg, end, use_db=True)
        except Exception as e:
            logger.exception("拉取 %s 失败: %s", code, e)
            self._send_json(
                {"error": f"拉取 {code} 数据失败（网络或数据源问题）: {e}"}, 500
            )
            return
        if df.empty:
            self._send_json(
                {
                    "error": (
                        f"未获取到 {code} 的K线数据。"
                        "若数据库无历史数据，请确认本地网络可访问数据源（东财/腾讯）"
                    )
                },
                404,
            )
            return

        records = df.to_dict(orient="records")
        for r in records:
            r["date"] = r["date"].strftime("%Y-%m-%d")
        self._send_json(
            {"data": records, "stock": {"code": code, "name": _stock_name(code)}},
            200,
        )

    def api_kline_db(self, params: dict):
        """仅从本地数据库读取日K线数据（不联网拉取）

        参数: code=股票代码, beg=开始日期YYYYMMDD/YYYY-MM-DD, end=结束日期（缺省为全部）
        返回: { data: [{date,open,close,high,low,volume,amount,turnover,...}], stock: {code,name} }
        """
        code = (params.get("code") or "").strip()
        if not code:
            self._send_json({"error": "缺少参数 code"}, 400)
            return

        from database.db import get_kline

        beg = (params.get("beg") or "").strip() or "1900-01-01"
        end = (params.get("end") or "").strip() or "2100-01-01"
        logger.info("API /api/kline_db: code=%s beg=%s end=%s", code, beg, end)
        df = get_kline(code, beg, end)
        if df.empty:
            self._send_json({"error": f"库中暂无 {code} 的K线数据"}, 404)
            return

        records = df.to_dict(orient="records")
        for r in records:
            r["date"] = r["date"].strftime("%Y-%m-%d")
        self._send_json(
            {"data": records, "stock": {"code": code, "name": _stock_name(code)}},
            200,
        )

    def api_index_kline(self, params: dict):
        """返回大盘指数日K线（默认沪深300 sh.000300，供买卖点预测的大盘情绪/波动率过滤使用）

        库中无该指数或尾部缺口（最新数据距今>4天）时，自动用 baostock 增量拉取入库；
        拉取失败（沙箱网络不可用等）时返回库内已有数据并提示。
        """
        import datetime as _dt
        import sys as _sys

        from database.db import get_kline, get_kline_max_date

        code = (params.get("code") or "sh.000300").strip()
        name = (params.get("name") or "沪深300指数").strip()

        max_dt = get_kline_max_date(code)
        today = _dt.date.today()
        need_fetch = False
        if not max_dt:
            need_fetch = True
        else:
            try:
                last = _dt.date.fromisoformat(max_dt)
                need_fetch = (today - last).days > 4
            except ValueError:
                need_fetch = True

        if need_fetch:
            try:
                _sys.path.insert(0, str(ROOT / "scripts"))
                from fetch_index import _login_baostock, fetch_index

                bs = _login_baostock()
                if bs:
                    try:
                        fetch_index(bs, code, name, "")
                    finally:
                        try:
                            bs.logout()
                        except Exception:
                            pass
            except Exception as e:
                logger.warning("指数增量拉取失败，返回库内已有数据: %s", e)

        df = get_kline(code, "1900-01-01", "2100-01-01")
        if df.empty:
            self._send_json(
                {"error": f"库中暂无 {code} 指数K线，可用本机执行 scripts\\fetch_index.py 拉取"},
                404,
            )
            return
        records = df.to_dict(orient="records")
        for r in records:
            r["date"] = r["date"].strftime("%Y-%m-%d")
        self._send_json({"data": records, "index": {"code": code, "name": name}}, 200)

    def api_stock_list(self, params: dict):
        """返回库中已有K线数据的股票列表（供下拉选择）"""
        from database.db import db_cursor

        with db_cursor() as cur:
            cur.execute(
                """SELECT DISTINCT k.symbol, COALESCE(s.name, '') AS name
                   FROM market_data.daily_kline k
                   LEFT JOIN market_data.stock_info s ON s.symbol = k.symbol
                   ORDER BY k.symbol"""
            )
            rows = cur.fetchall()

        stocks = [{"Code": r[0], "Name": r[1]} for r in rows]
        self._send_json({"data": stocks}, 200)

    def api_stock_catalog(self, params: dict):
        """返回 stock_info 表全部A股（代码+名称），供「下拉+输入」联想使用

        可选参数: keyword=模糊过滤（代码或名称，可空则返回全部，限量5000）
        """
        keyword = (params.get("keyword") or "").strip()
        from database.db import db_cursor

        sql = """SELECT symbol, COALESCE(name, '') AS name, market
                 FROM market_data.stock_info"""
        args: list = []
        if keyword:
            sql += " WHERE symbol LIKE %s OR name LIKE %s"
            args = [f"%{keyword}%", f"%{keyword}%"]
        sql += " ORDER BY symbol LIMIT 5000"

        with db_cursor() as cur:
            cur.execute(sql, args)
            rows = cur.fetchall()

        stocks = [
            {"Code": r[0], "Name": r[1], "Market": r[2]}
            for r in rows
        ]
        self._send_json({"data": stocks}, 200)

    def api_stock_info(self, params: dict):
        """查询股票基本信息（含上市日期、股本、市值，来自库表 stock_info）

        参数: code=股票代码
        返回: {symbol,name,market,list_date,industry,total_share,float_share,
               total_market_cap,float_market_cap}，list_date 为 'YYYY-MM-DD' 或 null
        """
        code = (params.get("code") or "").strip()
        if not code:
            self._send_json({"error": "缺少参数 code"}, 400)
            return

        from database.db import db_cursor

        with db_cursor() as cur:
            cur.execute(
                """SELECT symbol, name, market, list_date, industry,
                          total_share, float_share, total_market_cap, float_market_cap
                   FROM market_data.stock_info WHERE symbol = %s""",
                (code,),
            )
            row = cur.fetchone()
        if row is None:
            self._send_json({"error": f"库中无 {code} 的股票信息（请先导入股票列表）"}, 404)
            return
        self._send_json({
            "symbol": row[0],
            "name": row[1],
            "market": row[2],
            "list_date": row[3].strftime("%Y-%m-%d") if row[3] else None,
            "industry": row[4],
            "total_share": float(row[5]) if row[5] else None,
            "float_share": float(row[6]) if row[6] else None,
            "total_market_cap": float(row[7]) if row[7] else None,
            "float_market_cap": float(row[8]) if row[8] else None,
        }, 200)

    # ---------- 工具 ----------

    def _send_cors_headers(self):
        """允许 file:// 页面或任意来源跨域访问 API"""
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        """预检请求处理"""
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, obj: dict, status: int = 200):
        body = json.dumps(_sanitize(obj), ensure_ascii=False, default=_json_default).encode("utf-8")
        try:
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
            # 客户端提前断开（如全量拉取耗时较长时刷新/关闭页面）：业务数据已入库，忽略响应写失败
            logger.warning("客户端断开，响应未送达 %s: %s", self.path, e)

    def log_message(self, fmt, *args):
        logger.info("%s - %s", self.address_string(), fmt % args)


def main():
    parser = argparse.ArgumentParser(description="本地量化回测服务")
    parser.add_argument("--port", type=int, default=8000, help="服务端口，默认 8000")
    args = parser.parse_args()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), QuantHandler)
    print(f"量化工具服务已启动: http://127.0.0.1:{args.port}/")
    print(f"功能入口: /（index.html）, /kline.html, /macd.html, /backtest.html, /predict.html")
    print(f"数据API: /api/kline, /api/kline_db, /api/stock_catalog 等（浏览器拉数据时自动入库）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
        server.server_close()


if __name__ == "__main__":
    main()
