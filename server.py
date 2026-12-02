#!/usr/bin/env python3
"""台股妖股篩選系統 — 網頁版

  python3 server.py            # 啟動後自動開啟瀏覽器 http://localhost:8765
  python3 server.py --port 9000
"""
import argparse
import datetime as dt
import json
import os
import re
import threading
import types
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from urllib.parse import quote as quote_url

import bigorders
import etf
import perf
import revenue
import snapshots
import strategy
import yaogu

WEB_DIR = os.path.join(yaogu.BASE_DIR, "web")

# 網頁端自行依分數過濾，伺服器回傳較寬鬆的名單
SERVER_MIN_SCORE = 3

_lock = threading.Lock()
_histories = {}  # 交易日 -> history，供 K 線圖使用
_markets = {}  # 代號 -> 上市/上櫃，供即時報價使用
_backtests = {}  # 回測結果快取（歷史資料不變就不用重算）


_last_ref = {}


def run_screen(date_str, min_volume, small_cap, live=True):
    end = dt.datetime.strptime(date_str, "%Y%m%d").date() if date_str else dt.date.today()
    args = types.SimpleNamespace(min_score=SERVER_MIN_SCORE, min_volume=min_volume,
                                 small_cap=small_cap, lookback=yaogu.LOOKBACK, live=live,
                                 market_data=True, streaks=True)
    with _lock:
        res = yaogu.screen(end, args, log=False)
        history, trade_date = res["history"], res["trade_date"]
        _histories.clear()
        _histories[trade_date.strftime("%Y%m%d")] = history
        _markets.update({c: r["market"] for c, r in history[-1][1].items()})
        _last_ref["ref"] = res["ref"]  # 個股搜尋資料（search.py）需要處置股、注意股清單

        excluded = []
        picks = strategy.tomorrow_picks(history, res["ref"], small_cap,
                                        insti=res["insti"][-1], excluded=excluded,
                                        insti_hist=res["insti"])
        pre_total = []
        pre = strategy.pre_picks(history, res["ref"], small_cap, total=pre_total)

        # 明日候選、起漲前夕的股票不一定在雷達名單裡（分數或成交量未達門檻），
        # 另外算出完整明細（分數、漲幅、週轉率等），讓右側明細不缺欄位
        rev = _revenue_summary(history)
        _top3_market(rev, res["market"])
        overnight = strategy.overnight_picks(history, res["ref"])
        intraday = bool(res["live"] and not res["live"]["final"])
        overnight_live = overnight
        overnight, overnight_fixed = snapshots.fixed_overnight(
            trade_date.isoformat(), intraday, overnight,
            (res["live"] or {}).get("time", "")[:5] or dt.datetime.now().strftime("%H:%M"))
        daytrade = strategy.daytrade_watch(history, res["ref"])
        panic = strategy.panic_rebound(history)
        try:
            dip = strategy.dip_buy(history, res["ref"])
        except Exception as e:
            print(f"抄底名單計算失敗：{e}")
            dip = None
        try:
            daytrade_prev = strategy.daytrade_previous(history, res["ref"])
        except Exception as e:
            print(f"前一天當沖名單計算失敗：{e}")
            daytrade_prev = None
        try:
            daytrade_pool = strategy.daytrade_pool(history, res["ref"])
        except Exception as e:
            print(f"當沖即時掃描股票池計算失敗：{e}")
            daytrade_pool = []
        # 明日強勢候選中，今天 12:30 隔日沖名單也有的股票（盤中執行時就用當下的名單）
        snap = snapshots._load(trade_date.isoformat(), "preview")
        on_codes = {p["代號"] for p in (snap or {}).get("overnight", [])} | (
            {p["代號"] for p in overnight} if res["live"] and not res["live"]["final"] else set())
        for p in picks:
            p["隔日沖名單"] = p["代號"] in on_codes
        known = {r["代號"] for r in res["results"]}
        detail_args = types.SimpleNamespace(**{**vars(args), "min_volume": 0})
        details = {}
        top3_picks = ((rev or {}).get("top3") or {}).get("picks", [])
        pushed_on = (snap or {}).get("overnight", []) if snap else []
        for p in picks + pre + overnight + overnight_live + daytrade + pushed_on + (rev["picks"] if rev else []) + top3_picks:
            code = p["代號"]
            if code not in known and code not in details:
                row = yaogu.analyze(code, history, res["ref"], detail_args)
                if row:
                    details[code] = row
        # 回測只用到昨天為止的資料，盤中即時資料更新不影響結果
        bt_key = (history[0][0], history[-2][0])
        if bt_key not in _backtests:
            _backtests[bt_key] = (strategy.backtest(history, insti=res["insti"]),
                                  strategy.pre_backtest(history, market=res["market"]),
                                  strategy.overnight_backtest(history),
                                  strategy.pivot_stats(history))
        previous = _previous(history, res, small_cap)
        _radar_star(res["results"], trade_date, res["ref"])
    scanned = sum(1 for c in history[-1][1] if yaogu.is_common_stock(c))
    data = {"trade_date": trade_date.isoformat(), "scanned": scanned, "live": res["live"],
            "market_open": yaogu.market_open_now(), "results": res["results"], "radar_star": strategy.RADAR_STAR,
            "picks": picks, "backtest": _backtests[bt_key][0],
            "pre": pre, "pre_backtest": _backtests[bt_key][1],
            "market": res["market"][-1], "insti_ready": res["insti"][-1] is not None,
            "insti_excluded": excluded, "details": details, "etf": _etf_summary(), "etfs": etf.others(),
            "pre_total": pre_total[0] if pre_total else len(pre), "revenue": rev,
            "overnight": overnight, "overnight_fixed": overnight_fixed,
            # 盤中：推播後才符合條件的股票（回測規則同樣成立，但未推播、不計入績效）
            "overnight_new": [p for p in overnight_live if p["代號"] not in {x["代號"] for x in overnight}]
            if overnight_fixed and overnight_fixed["kind"] == "pushed" else [], "overnight_backtest": _backtests[bt_key][2],
            "daytrade": {"list": daytrade, "previous": daytrade_prev, "pool": daytrade_pool, "gap_rule": strategy.DAYTRADE_GAP, "rules": strategy.DAYTRADE, "research": strategy.DAYTRADE_RESEARCH},
            "panic": panic, "dip_buy": dip,
            "overnight_research": strategy.OVERNIGHT_RESEARCH, "previous": previous,
            "pivot_stats": _backtests[bt_key][3]}
    _last_ref["data"] = data
    try:
        snapshots.save(data)
    except Exception as e:
        print(f"名單存檔失敗：{e}")
    data["overnight_pushed"] = snapshots.pushed_overnight(data["trade_date"])
    try:
        # 存檔後再算，今天的名單也會列為「等待進場」；盤中預覽時今天還沒收盤，需要收盤價的交易不算出場
        final = not (res["live"] and not res["live"]["final"])
        # 收盤後：記錄今天當沖股票的大單買賣比（bigorders.py），實際績效依此分組
        if final and trade_date == dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date() and os.environ.get("GITHUB_ACTIONS"):
            try:
                bigorders.record(trade_date.isoformat(), perf.daytrade_codes(history))
            except Exception as e:
                print(f"大單紀錄失敗：{e}")
        data["perf"] = perf.compute(history, today_final=final)
        # 精選 3 檔：已經在持有中的（之前入選、還沒出場）標示，不用重複買
        holding = (data["perf"] or {}).get("top3_holding") or {}
        for p in ((data.get("revenue") or {}).get("top3") or {}).get("picks", []):
            first = holding.get(p["代號"])
            if first and first < data["revenue"]["top3"]["date"]:
                p["已持有"] = first
    except Exception as e:
        print(f"實際績效計算失敗：{e}")
        data["perf"] = None
    return data


def _radar_star(results, day, ref):
    """妖股雷達 ⭐：營收創 12 個月新高且年增 > 20%（strategy.RADAR_STAR）；處置股撮合慢、不易進出，不給 ⭐。"""
    try:
        rv = revenue.load_revenue([day])
    except Exception as e:
        print(f"妖股雷達 ⭐ 營收讀取失敗：{e}")
        return
    for r in results:
        f = revenue.features(rv, r["代號"], day)
        r["推薦"] = bool(f and f["high12"] and f["yoy"] > 20) and r["代號"] not in ref["disposal"]
        r["營收年增%"] = round(f["yoy"], 1) if f else None


def _previous(history, res, small_cap):
    """前一交易日名單對照；沒有存檔的名單用前一天的資料重新計算。"""
    prev_hist = history[:-1]  # 同一個物件重複使用，build_series 只需計算一次

    def slim(lst, extra=None):
        return [{"代號": p["代號"], "名稱": p["名稱"], "價格": p.get("收盤", p.get("現價")),
                 **(extra(p) if extra else {})} for p in lst]

    def recompute(kind):
        ref = res["ref"]
        if kind == "picks":
            lst = strategy.tomorrow_picks(prev_hist, ref, small_cap, insti=res["insti"][-2],
                                          insti_hist=res["insti"][:-1])
            return slim(lst, lambda p: {"進場區間": [p["計畫"]["levels"]["entry_low"],
                                                   p["計畫"]["levels"]["entry_high"]]})
        if kind == "pre":
            return slim(strategy.pre_picks(prev_hist, ref, small_cap),
                        lambda p: {"突破價": p["計畫"]["levels"]["trigger"]})
        if kind == "overnight":  # 沒有盤中存檔時，以前一天收盤資料推算（買進價為前一天收盤價）
            return slim(strategy.overnight_picks(prev_hist, ref))
        if kind == "top3":
            rev = revenue.load_revenue([d for d, _ in prev_hist])
            return slim(revenue.top3(prev_hist, rev)["picks"])
        return []

    try:
        return snapshots.previous(history, recompute)
    except Exception as e:
        print(f"前一交易日對照失敗：{e}")
        return None


def _top3_market(rev, market):
    """精選 3 檔大盤濾網：加權指數 20 日均線比 5 個交易日前高（月線上揚）才進場，否則名單只供觀察。
    research/regime_filter.py（2015/04～2026/11，收盤買、停損 -10%）：訓練期 +3.17% → +3.55%、驗證期 +3.61% → +4.15%。"""
    T = (rev or {}).get("top3")
    if not T:
        return
    now, before = (market[-1] if market else None), (market[-6] if len(market) >= 6 else None)
    if not now or not before:
        T["market"] = None
        return
    up = now["ma20"] > before["ma20"]
    T["market"] = {"close": now["close"], "ma20": now["ma20"], "ma20_prev": before["ma20"], "up": up,
                   "live": bool(now.get("live"))}
    T["paused"] = not up
    if not up:
        for p in T["picks"]:
            p["暫停"] = True


def _revenue_summary(history):
    """營收動能分頁資料；抓不到時不影響其他分頁。"""
    try:
        return revenue.summary(history)
    except Exception as e:
        print(f"營收動能資料讀取失敗：{e}")
        return None


def _etf_summary():
    """ETF 專區的 0050 資料；抓不到時不影響其他分頁。"""
    try:
        return etf.summary()
    except Exception as e:
        print(f"0050 資料讀取失敗：{e}")
        return None


def quote(code):
    market = _markets.get(code)
    if market is None:
        return None
    return yaogu.fetch_mis([(code, market)]).get(code)


def chart_data(code, date_str):
    history = _histories.get(date_str)
    if history is None:
        return None
    bars = []
    for d, day in history:
        r = day.get(code)
        if r and r["close"] is not None and r["open"] is not None:
            bars.append({"date": d.isoformat(), "open": r["open"], "high": r["high"],
                         "low": r["low"], "close": r["close"], "volume": int(r["volume"] / 1000)})
    return bars


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEB_DIR, **kw)

    def log_message(self, fmt, *a):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/api/screen":
                self.send_json(run_screen(q.get("date"),
                                          float(q.get("min_volume", 500)),
                                          float(q.get("small_cap", 10))))
            elif url.path == "/api/quote":
                q_ = quote(q.get("code", ""))
                self.send_json({"quote": q_, "market_open": yaogu.market_open_now()})
            elif url.path == "/api/search":
                import search
                if not _histories or "data" not in _last_ref:
                    self.send_json({"error": "請先執行篩選"}, 404)
                else:
                    self.send_json(search.build(next(iter(_histories.values())), _last_ref.get("ref"), _last_ref["data"]))
            elif url.path == "/api/mis":
                # 盤中到價提醒：與 cloudflare/worker.js 相同，只轉接證交所即時報價
                ex = q.get("ex_ch", "")
                if not re.fullmatch(r"(tse|otc)_[0-9A-Z]{4,6}\.tw(\|(tse|otc)_[0-9A-Z]{4,6}\.tw){0,79}", ex):
                    self.send_json({"error": "bad request"}, 400)
                else:
                    self.send_json(yaogu.fetch_json(
                        f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch={quote_url(ex)}",
                        retries=1, interval=0))
            elif url.path == "/api/chart":
                bars = chart_data(q.get("code", ""), q.get("date", "").replace("-", ""))
                if bars is None:
                    self.send_json({"error": "請先執行篩選"}, 404)
                else:
                    self.send_json({"bars": bars})
            else:
                super().do_GET()
        except Exception as e:
            self.send_json({"error": str(e)}, 500)


def main():
    p = argparse.ArgumentParser(description="台股妖股篩選系統 網頁版")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="不要自動開啟瀏覽器")
    args = p.parse_args()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://localhost:{args.port}"
    print(f"妖股篩選網頁已啟動：{url}　（按 Ctrl+C 停止）")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
