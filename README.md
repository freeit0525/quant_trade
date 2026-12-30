# quant_trade

A 股短线量化工具：行情查看、MACD 信号、12 因子买卖点预测、策略回测。  
数据存远程 PostgreSQL；后端为单文件 Python `http.server`，前端为纯静态页面（无构建）。

## 目录结构

```
quant_trade/
├── server.py            # 启动入口：JSON API + 托管 web/ 静态页
├── web/                 # 前端页面与共享 JS/CSS
│   ├── index.html       # 入口导航
│   ├── kline.html       # K线查看
│   ├── macd.html        # MACD 指标/金叉死叉
│   ├── predict.html     # 买卖点预测（12 因子）
│   ├── backtest.html    # 策略回测
│   ├── predict-engine.js
│   ├── stock-picker.js / stock-picker.css
│   └── query-history.js / ui-modal.js
├── config/              # 配置（.env 加载）
├── data/                # DataFetcher：akshare/东财/baostock/腾讯 抓取与指标计算
├── database/            # db.py：PostgreSQL 访问层
├── utils/               # 日志等公共工具
├── scripts/             # 定时同步、历史补齐、监控与一次性运维脚本
│   ├── daily_sync_kline.py / daily_sync_kline_supervisor.py    # 每日增量同步 K 线
│   ├── backfill_kline_batch.py / backfill_kline_supervisor.py  # 缺 K 线股票批量补齐
│   ├── backfill_fund_flow.py / backfill_fund_flow_supervisor.py# 资金流补齐（东财）
│   ├── monitor_backfill.py                                     # 补齐进度监控
│   ├── init_db.py / fetch_index.py / backfill_indicators.py 等 # 建库、指数、指标等
│   └── macd_calculator.py / qry_macd.py                        # MACD 小工具
├── logs/                # 运行日志与进度/失败 JSON
├── docs/                # 文档
├── tests/               # 单元测试
├── cache/               # 行情缓存（git 忽略）
└── _libs/               # 随仓库携带的 Python 依赖
```

## 启动

在项目根目录执行：

```
.venv\Scripts\python.exe server.py --port 8000
```

打开 `http://127.0.0.1:8000/`（`index.html`）。

## 页面

| 页面 | 路径 | 说明 |
|---|---|---|
| 入口导航 | `/` | 功能卡片入口 |
| K线展示 | `/kline.html` | 日 K、MA、成交量，支持区间缩放与股票搜索 |
| MACD 计算 | `/macd.html` | DIF/DEA、金叉死叉与次日推演 |
| 买卖点预测 | `/predict.html` | 12 因子评分与买卖时机/支撑压力/形态概率，结果落库复盘 |
| 策略回测 | `/backtest.html` | 26 种策略与 predictModel，参数化回测、结果保存；可加载/删除已保存策略 |

## 常用脚本（均在项目根目录执行）

```
# 每日增量同步 K 线（建议收盘后）
.venv\Scripts\python.exe scripts\daily_sync_kline.py --sleep 0.5
.venv\Scripts\python.exe scripts\daily_sync_kline_supervisor.py --sleep 0.5 --watchdog-sec 480

# 缺 K 线股票批量补齐（baostock，断点续传）
.venv\Scripts\python.exe scripts\backfill_kline_supervisor.py --batch-size 100 --pause 30 --sleep 0.8

# 资金流补齐（东财，断点续传）
.venv\Scripts\python.exe scripts\backfill_fund_flow_supervisor.py --sleep 1.0 --retries 2

# 补齐进度/失败清单
.venv\Scripts\python.exe scripts\monitor_backfill.py --interval 5
.venv\Scripts\python.exe scripts\monitor_backfill.py --failed-only
```

日志与进度统一写到 `logs/`（`_daily_sync_kline.log`、`_backfill_kline.log`、`_backfill_ff.log` 及对应 `*_progress.json` / `*_failed.json`）。  
所有脚本都会自动定位项目根目录，不依赖当前工作目录；但 `.env` 与 `cache/` 按根目录约定放置，建议仍在根目录运行。

## 配置

项目根目录 `.env`：

```
DB_HOST=...
DB_PORT=5432
DB_NAME=quant_trade
DB_USER=...
DB_PASSWORD=...
TUSHARE_TOKEN=...   # 可选
```

## 文档

- [docs/系统功能说明.md](docs/系统功能说明.md)：页面、预测模型、市场过滤、数据抓取与数据库表结构
- [docs/predict-model-summary.md](docs/predict-model-summary.md)：12 因子预测模型迭代总结（含已移除页面的历史记录）
- [docs/backtest-all-strategies.md](docs/backtest-all-strategies.md)：全策略回测对比

## 说明

- 原根目录的 `_daily_sync_kline.py`、`_backfill_*.py`、`_monitor_backfill.py`、`_qry_macd.py`、`macd_calculator.py` 已统一移入 `scripts/` 并去掉下划线前缀；如外部计划任务/supervisor 配了旧路径，请同步改为 `scripts\...`。
- 原根目录的 HTML/JS/CSS 已移入 `web/`，访问 URL 不变（`/kline.html` 等）。
