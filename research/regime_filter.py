#!/usr/bin/env python3
"""大盤濾網研究（2026-12，檢討 2026/10～11 實際績效後）。

2026-10-06 起加權指數從 49,822 跌到 41,120（-17%），精選 3 檔、營收動能、雷達 ⭐、抄底名單實際績效全面虧損。
這裡用同一份交易，比較「大盤轉弱時暫停新進場」的各種濾網，看 11 年回測與最近期間是否都有改善。

A. 精選 3 檔（現行規則）：營收動能＋今天突破 60 日新高、日均量 ≥ 1000 張、站上季線、成交值前 3；
   選股當天收盤買、停損 -10%（盤中跌破、跳空用開盤價）、最多持有 20 天。
B. 抄底名單：市場廣度 < 20%、距 60 日高點（還原）跌 ≥ 30%、日均量 ≥ 1000 張、股價 ≥ 10；
   隔天開盤買、停損 -10%、持有 20 天。比較「每天都買」與「每波只買第一天」（廣度跌破 20% 前 10 天都在 20% 以上）。

濾網都用選股當天收盤後已知的資料。報酬含除權息還原、已扣成本 0.585%。

  python3 research/regime_filter.py            # 驗證期為最後 25%
  SINCE=20251001 python3 research/regime_filter.py
"""
import json
import os
import sys
from collections import defaultdict, deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import revenue_long as L  # noqa: E402
import revenue_study as R  # noqa: E402

COST = 0.585
HOLD = 20
STOP = 0.10
LIVE_FROM = "20261006"   # 實際績效開始追蹤的日子


def load_taiex():
    p = os.path.join(L.CACHE_DIR, "taiex.json")
    t = json.load(open(p)) if os.path.exists(p) else {}
    t.pop("_fetched_at", None)
    return {k: v for k, v in t.items() if v}


class Pos:
    __slots__ = ("code", "t", "entry", "cum", "last", "k", "tag")

    def __init__(self, code, t, entry, tag):
        self.code, self.t, self.entry, self.tag = code, t, entry, tag
        self.cum, self.last, self.k = 0.0, entry, 0


def main():
    days = L.trading_days()
    n = len(days)
    split = int(n * 0.75)
    if os.environ.get("SINCE"):
        split = next(i for i, d in enumerate(days) if d >= os.environ["SINCE"])
    rev = R.load_revenue()
    taiex = load_taiex()
    window = deque(maxlen=61)
    adj = defaultdict(lambda: deque(maxlen=61))   # 代號 → 還原指數（含當天）
    positions = []
    trades = []          # (策略, 選股日 t, 報酬)
    regime = {}          # t → 當天收盤後的大盤狀態
    breadth_hist = []
    tx_closes = []

    for t, ymd in enumerate(days):
        day = {}
        for m in ("twse", "tpex"):
            for r in json.load(open(os.path.join(L.CACHE_DIR, f"{m}_{ymd}.json"), encoding="utf-8")):
                if None not in (r["close"], r["open"], r["high"], r["low"], r["change"]):
                    day[r["code"]] = (r["open"], r["high"], r["low"], r["close"], r["change"], r["volume"])
        window.append(day)

        # 部位：隔天開盤買的這天先進場；停損與持有天數
        still = []
        for p in positions:
            x = day.get(p.code)
            if not x:
                still.append(p)
                continue
            o, h, l, c, ch, v = x
            first = False
            if p.entry is None:
                p.entry, p.last, first = o, c, True
            else:
                if p.last and p.last - (c - ch) > p.last * 0.003:   # 除權息缺口還原
                    p.cum += p.last - (c - ch)
                p.last = c
            p.k += 1
            a = p.cum
            stop = p.entry * (1 - STOP)
            out = None
            if l + a <= stop:
                out = stop if first or o + a > stop else o + a
            elif p.k >= HOLD:
                out = c + a
            if out is not None:
                ret = (out / p.entry - 1) * 100
                if -70 < ret < 300:
                    trades.append((p.tag, p.t, ret - COST))
                continue
            still.append(p)
        positions = still

        # 市場廣度（流動股還原價站上 20 日均線比例）、等權指數
        above = tot = 0
        for code, (o, h, l, c, ch, v) in day.items():
            if len(code) != 4 or not code.isdigit() or code[0] == "0":
                continue
            prev = c - ch
            if prev <= 0:
                continue
            g = ch / prev
            q = adj[code]
            if not -0.11 < g < 0.11:
                q.clear()
            q.append((q[-1] if q else 1.0) * (1 + g))
            vols = [w[code][5] for w in list(window)[-20:] if code in w]
            if len(q) >= 20 and len(vols) == 20 and sum(vols) / 20 >= 500_000:
                tot += 1
                above += q[-1] > sum(list(q)[-20:]) / 20
        breadth = above / tot if tot else None
        breadth_hist.append(breadth)
        tx = taiex.get(ymd)
        tx_closes.append(tx)
        st = {"breadth": breadth}
        if tx and len(tx_closes) >= 65 and all(tx_closes[-65:]):
            ma20 = sum(tx_closes[-20:]) / 20
            ma20_5 = sum(tx_closes[-25:-5]) / 20
            ma60 = sum(tx_closes[-60:]) / 60
            st.update(tx=tx, above20=tx > ma20, above60=tx > ma60, ma20_up=ma20 > ma20_5,
                      dd60=tx / max(tx_closes[-60:]) - 1, r20=tx / tx_closes[-21] - 1)
        regime[t] = st

        if len(window) < 61 or t + 1 >= n:
            continue
        past_days = list(window)[:-1]

        # A. 精選 3 檔
        chosen = []
        for code, (o, h, l, c, ch, v) in day.items():
            if len(code) != 4 or not code.isdigit() or code[0] == "0" or c < 10:
                continue
            past = [w[code] for w in past_days if code in w]
            if len(past) < 59 or c <= max(x[1] for x in past[-60:]):
                continue
            last20 = past[-19:] + [day[code]]
            if sum(x[5] for x in last20) / 20 < 1_000_000:
                continue
            if c <= (sum(x[3] for x in past[-59:]) + c) / 60:
                continue
            f = R.rev_features(rev, code, ymd)
            if f and f["high12"] and f["yoy"] > 20:
                chosen.append((sum(x[3] * x[5] for x in last20), code))
        chosen.sort(reverse=True)
        for _, code in chosen[:3]:
            positions.append(Pos(code, t, day[code][3], "top3"))

        # B. 抄底名單
        if breadth is not None and breadth < 0.20:
            first_day = all(b is not None and b >= 0.20 for b in breadth_hist[-11:-1])
            for code, (o, h, l, c, ch, v) in day.items():
                if len(code) != 4 or not code.isdigit() or code[0] == "0" or c < 10:
                    continue
                q = adj[code]
                if len(q) < 60:
                    continue
                vols = [w[code][5] for w in list(window)[-20:] if code in w]
                if len(vols) < 20 or sum(vols) / 20 < 1_000_000:
                    continue
                hi = max(list(q)[-60:])   # 簡化：用收盤還原指數的 60 日最高
                if q[-1] / hi - 1 <= -0.30:
                    positions.append(Pos(code, t, None, "dip_first" if first_day else "dip_later"))

    # ---- 報表 ----
    def stat(xs):
        if not xs:
            return "  n=    0"
        xs = sorted(xs)
        return f"n={len(xs):5d} 勝率{sum(x > 0 for x in xs) / len(xs) * 100:5.1f}% 平均{sum(xs) / len(xs):+6.2f}%"

    live = next((i for i, d in enumerate(days) if d >= LIVE_FROM), n)
    print(f"行情 {days[60]} ～ {days[-1]}；訓練期到 {days[split - 1]}，驗證期從 {days[split]}；實盤期從 {days[live]}；已扣成本")
    print(f"加權指數資料：{min(taiex) if taiex else '無'} ～ {max(taiex) if taiex else '無'}\n")

    filters = {
        "不加濾網": lambda s: True,
        "加權在月線上": lambda s: s.get("above20"),
        "加權在季線上": lambda s: s.get("above60"),
        "月線上揚": lambda s: s.get("ma20_up"),
        "月線上或季線上": lambda s: s.get("above20") or s.get("above60"),
        "離60日高跌<5%": lambda s: s.get("dd60") is not None and s["dd60"] > -0.05,
        "離60日高跌<8%": lambda s: s.get("dd60") is not None and s["dd60"] > -0.08,
        "廣度≥30%": lambda s: s["breadth"] is not None and s["breadth"] >= 0.30,
        "廣度≥40%": lambda s: s["breadth"] is not None and s["breadth"] >= 0.40,
    }
    has_tx = [t for t in regime if "tx" in regime[t]]
    tx_from = min(has_tx) if has_tx else n

    top = [(t, r) for g, t, r in trades if g == "top3"]
    print(f"== A. 精選 3 檔（有加權指數資料的期間：從 {days[tx_from] if tx_from < n else '無'}）")
    for name, f in filters.items():
        sel = [(t, r) for t, r in top if t >= tx_from and f(regime[t])]
        tr = [r for t, r in sel if t < split]
        te = [r for t, r in sel if split <= t < live]
        lv = [r for t, r in sel if t >= live]
        print(f"{name:12s} 訓練 {stat(tr)}  驗證 {stat(te)}  實盤期 {stat(lv)}")
    # 逐年：濾網有沒有每年都改善
    print("\n逐年平均（不加濾網 → 加權在月線上 → 加權在季線上；括號為筆數）")
    years = sorted({days[t][:4] for t, _ in top if t >= tx_from})
    for y in years:
        cells = []
        for name in ("不加濾網", "加權在月線上", "加權在季線上"):
            xs = [r for t, r in top if t >= tx_from and days[t][:4] == y and filters[name](regime[t])]
            cells.append(f"{sum(xs) / len(xs):+6.2f}%({len(xs):3d})" if xs else "     —     ")
        print(f"  {y}  " + "  ".join(cells))

    print("\n== B. 抄底名單（廣度 < 20%）")
    for tag, label in (("dip_first", "每波第一天"), ("dip_later", "之後每天"), (None, "全部")):
        xs = [(t, r) for g, t, r in trades if (g == tag if tag else g.startswith("dip"))]
        tr = [r for t, r in xs if t < split]
        te = [r for t, r in xs if split <= t < live]
        lv = [r for t, r in xs if t >= live]
        nd = len({t for t, _ in xs})
        print(f"{label:8s} 天數 {nd:3d}  訓練 {stat(tr)}  驗證 {stat(te)}  實盤期 {stat(lv)}")
    # 逐日平均（每天等權，避免一天 300 檔蓋過其他事件）
    byday = defaultdict(list)
    for g, t, r in trades:
        if g.startswith("dip"):
            byday[(t, g)].append(r)
    print("\n抄底逐日（每天等權）：")
    for (t, g), xs in sorted(byday.items()):
        print(f"  {days[t]} {'首日' if g == 'dip_first' else '    '} 檔數{len(xs):4d} 平均{sum(xs) / len(xs):+6.2f}% 勝率{sum(x > 0 for x in xs) / len(xs) * 100:5.1f}%")


if __name__ == "__main__":
    main()
