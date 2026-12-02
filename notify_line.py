#!/usr/bin/env python3
"""把明日強勢候選傳到 LINE（LINE 官方帳號 Messaging API 推播）。

以 Flex Message 輪播卡片發送：每檔股票一張卡片（價格、進場區間、停損、兩段停利、
理由、風險），最後一張是回測成績。整組卡片是同一則訊息，只算 1 則額度。
若 LINE 不接受卡片格式，會自動改傳純文字版。

需要環境變數：
  LINE_CHANNEL_ACCESS_TOKEN  Messaging API 的 Channel access token（長期）
  LINE_SEND_TO               all（預設）：群發給所有加官方帳號為好友的人
                             me：只傳給 LINE_USER_ID
  LINE_USER_ID               LINE_SEND_TO=me 時的接收者 User ID（U 開頭 33 碼）

額度：免費方案每月 200 則，群發時依人數計算（每天 1 次推播 × 好友人數）。

  python3 notify_line.py            # 讀取 site/data/latest.json 並發送
  python3 notify_line.py --dry-run  # 印出純文字版與卡片 JSON，不發送
  python3 notify_line.py --force    # 同一交易日已發送過仍再發送

同一個交易日只會發送一次（記錄在 data/cache/line_sent_YYYYMMDD），
所以每天兩次的排程不會重複通知。
"""
import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LATEST = os.path.join(BASE_DIR, "site", "data", "latest.json")
CACHE_DIR = os.path.join(BASE_DIR, "data", "cache")
SITE_URL = os.environ.get("SITE_URL", "https://ghiting76914-sys.github.io/tw-yaogu-screener/")
MAX_PICKS = 5

# 明日強勢候選依訊號日是否鎖漲停的回測（main() 從資料填入）
BY_LOCK = None

# 卡片標題；盤中預覽時由 main() 改成「盤中預覽 HH:MM」
TITLE, ICON = "明日強勢候選", "📈"
PREVIEW_NOTE = "盤中預覽：成交量已換算成全天預估、尚未排除法人賣超，名單會隨收盤變動；正式名單收盤後推播。"

UP = "#D1242F"      # 台股紅漲
DOWN = "#1A7F37"    # 綠跌
ACCENT = "#C2410C"
INK = "#1C1B19"
MUTED = "#8A867E"
SOFT = "#F4F2EE"


def rel(x, base):
    return f"{(x / base - 1) * 100:+.1f}%"


def backtest_line(data):
    h = data["backtest"].get("plan")
    if not h:
        return None
    return f"回測（照操作計畫）：平均 {h['avg']:+.2f}%、勝率 {h['win']}%（{h['trades']} 筆）"


# ---------------------------------------------------------------- 純文字版（備援）

def build_texts(data):
    picks = data["picks"][:MAX_PICKS]
    footer = []
    if len(data["picks"]) > MAX_PICKS:
        footer.append(f"另有 {len(data['picks']) - MAX_PICKS} 檔，請見網頁。")
    if backtest_line(data):
        footer.append("📊 " + backtest_line(data))
    if TITLE != "明日強勢候選":
        footer.append("⏰ " + PREVIEW_NOTE)
    footer += ["⚠️ 規則選股的觀察名單，非投資建議，請自行控管風險。",
               f"完整內容與 K 線：{SITE_URL}#picks"]

    if not picks:
        return ["\n".join([f"{ICON} {TITLE}｜{data['trade_date']}", "",
                           "今天沒有符合條件的股票。", "條件刻意設得嚴格，沒有好機會時寧可空手。", "",
                           *footer])]
    texts = []
    for i, p in enumerate(picks, 1):
        plan = p["計畫"]
        lines = [
            f"{ICON} {TITLE}｜{data['trade_date']}（{i}/{len(picks)}）", "",
            f"{p['名稱']} {p['代號']}（{p['市場']}）",
            f"{'收盤' if TITLE == '明日強勢候選' else '現價'} {p['收盤']:g}（{p['漲跌%']:+.2f}%）強度 {p['強度']}",
            "今日新上榜" if p.get("連續上榜", 1) <= 1 else f"連續上榜 {p['連續上榜']} 天", "",
            "【操作】",
            f"・進場：{plan['entry']}",
            f"・停損：{plan['stop']}",
            f"・目標一：{plan['tp1']}",
            f"・目標二：{plan['tp2']}",
            f"・期限：{plan['exit']}", "",
            "【理由】", *[f"・{r}" for r in p["理由"]], "",
            "【風險】", *[f"・{r}" for r in p["風險"]],
        ]
        if i == len(picks):
            lines += ["", "──────────", *footer]
        texts.append("\n".join(lines))
    return texts


# ---------------------------------------------------------------- Flex 卡片

def text(t, **kw):
    return {"type": "text", "text": str(t), **kw}


def level_row(label, value, note, color, note_color=None):
    return {
        "type": "box", "layout": "horizontal", "spacing": "sm", "paddingAll": "8px",
        "contents": [
            text(label, size="sm", color=MUTED, flex=3, gravity="center"),
            text(value, size="md", weight="bold", color=color, flex=4, align="end", gravity="center"),
            text(note, size="xs", color=note_color or color, flex=3, align="end", gravity="center"),
        ],
    }


def bullets(items, mark, color):
    return [{"type": "box", "layout": "baseline", "spacing": "sm", "contents": [
        text(mark, size="xs", color=color, flex=0),
        text(it, size="xs", color=INK, wrap=True, flex=1),
    ]} for it in items]


def lock_line(p):
    if BY_LOCK is None or p.get("鎖漲停") is None:
        return ""
    L = BY_LOCK
    if p["鎖漲停"]:
        on, ch = L["locked"]["overnight"], L["locked"]["chase"]
        return (f"🔒 今天收盤鎖漲停：機會在今天收盤前（隔日沖回測 {on['avg']:+.2f}%）"
                + ("，12:30 已列入隔日沖名單" if p.get("隔日沖名單") else "")
                + f"。明天開盤追價回測 {ch['avg']:+.2f}%，不建議追。") if on and ch else ""
    pl = L["unlocked"]["plan"]
    return f"今天沒有鎖漲停：照計畫進場回測 {pl['avg']:+.2f}%（勝率 {pl['win']}%），僅供觀察。" if pl else ""


def after_hours_open():
    """現在還趕得上今天的盤後定價交易（14:00～14:30，以收盤價成交）嗎？"""
    now = dt.datetime.now()
    return now.hour < 14 or (now.hour == 14 and now.minute < 25)


def top3_bubble(data):
    """明日精選 3 檔（營收動能＋突破 60 日新高，持有 20 天）。"""
    rev = data.get("revenue") or {}
    T, R = rev.get("top3") or {}, rev.get("top3_research") or {}
    if not T.get("picks"):
        return None
    rows = []
    for p in T["picks"]:
        rows += [
            {"type": "box", "layout": "baseline", "spacing": "sm", "contents": [
                text(f"#{p['排名']}", size="sm", weight="bold", color=UP, flex=1),
                text(f"{p['名稱']} {p['代號']}" + ("（已持有）" if p.get("已持有") else ""), size="md", weight="bold", color=INK, flex=6),
                text(f"{p['收盤']:g}", size="sm", color=INK, flex=3, align="end"),
            ]},
            text(f"{p['已持有'][5:].replace('-', '/')} 已入選、還在持有期，不用再買" if p.get("已持有")
                 else " · ".join(p["理由"][:2]), size="xxs", color=MUTED, wrap=True),
        ]
    tr, te = R.get("train", {}), R.get("test", {})
    cb = R.get("close_buy") or {}
    today_buy = after_hours_open() and T.get("date") == data["trade_date"] == dt.date.today().isoformat()
    how = ("🎯 今天盤後定價買進 3 檔" if today_buy else "🎯 明天開盤買進 3 檔")
    how_note = (f"14:00～14:30 下「盤後定價」買單，以今天收盤價成交；回測比隔天開盤買每筆多約 1%"
                f"（{cb.get('train', {}).get('avg', 0):+.2f}%～{cb.get('test', {}).get('avg', 0):+.2f}%）。來不及就明天開盤買。"
                if today_buy else "今天的盤後定價（14:00～14:30）已結束，明天開盤買進。")
    if T.get("paused"):  # 大盤月線下彎：暫停買進（server._top3_market）
        M, MF = T.get("market") or {}, R.get("market_filter") or {}
        how = "⏸ 大盤月線下彎，今天不買"
        how_note = (f"加權 20 日均線 {M.get('ma20', 0):,.0f}，比 5 個交易日前（{M.get('ma20_prev', 0):,.0f}）低，暫停買進，名單只供觀察；"
                    f"已持有的照原本停損與出場日。11 年回測只在月線上揚時買：每筆 "
                    f"{MF.get('train', {}).get('avg', 0):+.2f}%～{MF.get('test', {}).get('avg', 0):+.2f}%"
                    f"（不加濾網 {MF.get('none', {}).get('train', 0):+.2f}%～{MF.get('none', {}).get('test', 0):+.2f}%）。")
        today_buy = False
    return {
        "type": "bubble", "size": "mega",
        "header": {"type": "box", "layout": "vertical", "backgroundColor": UP, "paddingAll": "16px", "spacing": "xs",
                   "contents": [text(f"明日精選 · {T['date'][5:].replace('-', '/')}", size="xxs", color="#FFE4E1"),
                                text(how, size="lg", weight="bold", color="#FFFFFF"),
                                text(f"持有 {T['hold']} 個交易日，跌破進場價 -{T.get('stop', 10)}% 停損", size="xs", color="#FFE4E1")]},
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "paddingAll": "16px", "contents": [
            text("營收創 12 個月新高、年增 > 20%、站上季線，今天收盤突破 60 日新高，依成交值前 3。",
                 size="xs", color=MUTED, wrap=True),
            text(how_note, size="xs", color=UP if today_buy else INK, weight="bold" if today_buy else "regular", wrap=True),
            {"type": "separator"}, *rows, {"type": "separator"},
            text(f"📊 11 年回測（停損 -{R.get('stop', 10)}%）：每筆平均 {tr.get('avg', 0):+.2f}%～{te.get('avg', 0):+.2f}%，"
                 f"最差 {R.get('worst', 0)}%；超過一半會停損或小賠，請分散並控制資金。",
                 size="xxs", color=MUTED, wrap=True),
        ]},
        "footer": {"type": "box", "layout": "vertical", "paddingAll": "12px", "contents": [
            {"type": "button", "style": "primary", "color": UP, "height": "sm",
             "action": {"type": "uri", "label": "看精選理由與 K 線", "uri": SITE_URL}}]},
    }


def stock_bubble(p, i, n, trade_date):
    lv = p["計畫"]["levels"]
    c = p["收盤"]
    hi_color = "#FF6B6B" if p["漲跌%"] > 0 else "#5BD58A"  # 深色標題列上的漲跌色
    return {
        "type": "bubble", "size": "mega",
        "header": {
            "type": "box", "layout": "vertical", "backgroundColor": INK, "paddingAll": "16px", "spacing": "xs",
            "contents": [
                text(f"{TITLE} · {trade_date[5:].replace('-', '/')} · {i}/{n} · "
                     + ("今日新上榜" if p.get("連續上榜", 1) <= 1 else f"連續上榜 {p['連續上榜']} 天"),
                     size="xxs", color="#BDB8AE"),
                {"type": "box", "layout": "baseline", "spacing": "sm", "contents": [
                    text(p["名稱"], size="xl", weight="bold", color="#FFFFFF", flex=0),
                    text(f"{p['代號']} {p['市場']}", size="sm", color="#BDB8AE", flex=0),
                ]},
                {"type": "box", "layout": "baseline", "spacing": "sm", "contents": [
                    text(f"{c:g}", size="xxl", weight="bold", color=hi_color, flex=0),
                    text(f"{p['漲跌%']:+.2f}%", size="md", weight="bold", color=hi_color, flex=0),
                    text(f"強度 {p['強度']}", size="sm", color="#FDBA74", align="end"),
                ]},
            ],
        },
        "body": {
            "type": "box", "layout": "vertical", "spacing": "md", "paddingAll": "16px",
            "contents": [
                {"type": "box", "layout": "vertical", "backgroundColor": SOFT, "cornerRadius": "10px",
                 "paddingAll": "4px", "contents": [
                     level_row("進場區間", f"{lv['entry_low']:g}～{lv['entry_high']:g}",
                               f"{rel(lv['entry_low'], c)}～{rel(lv['entry_high'], c)}", INK, MUTED),
                     level_row("停損", f"{lv['stop']:g}", rel(lv["stop"], c), DOWN),
                     level_row("目標一", f"{lv['tp1']:g}", f"{rel(lv['tp1'], c)} 賣半", UP),
                     level_row("目標二", f"{lv['tp2']:g}", f"{rel(lv['tp2'], c)} 全出", UP),
                 ]},
                text("開盤在進場區間才買，盤中跌破停損立即出場；到目標一後停損移到成本價，最多持有 3 天。",
                     size="xxs", color=MUTED, wrap=True),
                *([text(lock_line(p), size="xs", weight="bold", wrap=True,
                        color=ACCENT if p.get("鎖漲停") else MUTED)] if lock_line(p) else []),
                {"type": "separator"},
                text("為什麼入選", size="sm", weight="bold", color=UP),
                *bullets(p["理由"][:4], "✓", UP),
                text("風險", size="sm", weight="bold", color=ACCENT),
                *bullets(p["風險"][:2], "!", ACCENT),
            ],
        },
        "footer": {
            "type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px",
            "contents": [
                {"type": "button", "style": "primary", "color": ACCENT, "height": "sm",
                 "action": {"type": "uri", "label": "看 K 線與完整分析", "uri": f"{SITE_URL}#picks"}},
                {"type": "button", "style": "link", "height": "sm",
                 "action": {"type": "uri", "label": "Yahoo 股市即時報價",
                            "uri": f"https://tw.stock.yahoo.com/quote/{p['代號']}"}},
            ],
        },
    }


def stat(label, value, color):
    return {"type": "box", "layout": "vertical", "flex": 1, "contents": [
        text(label, size="xxs", color=MUTED),
        text(value, size="lg", weight="bold", color=color)]}


def summary_bubble(data):
    bt = data["backtest"]
    h = bt.get("plan")
    contents = [text("📊 這套規則的回測成績", size="md", weight="bold", color=INK)]
    if h:
        contents += [
            text(f"{bt['from']} ～ {bt['to']}，共 {h['trades']} 筆交易，"
                 f"{'已排除法人賣超、' if bt.get('insti_filter') else ''}已扣手續費與證交稅",
                 size="xxs", color=MUTED, wrap=True),
            {"type": "box", "layout": "horizontal", "contents": [
                stat("平均報酬", f"{h['avg']:+.2f}%", UP if h["avg"] > 0 else DOWN),
                stat("勝率", f"{h['win']}%", INK),
                stat("最差一筆", f"{h['worst']:+.1f}%", DOWN),
            ]},
            {"type": "separator"},
            text("勝率不到一半，獲利靠少數大漲的股票，一定要嚴守停損。" if h["win"] < 50
                 else "回測期間短，不代表未來表現。", size="xs", color=INK, wrap=True),
        ]
    excluded = data.get("insti_excluded") or []
    if not data.get("insti_ready"):
        contents.append(text("三大法人買賣超 15:00 後才公布，這份收盤後名單尚未排除法人賣超。", size="xs", color=MUTED, wrap=True))
    if excluded:
        contents.append(text(f"已排除三大法人賣超：{'、'.join(excluded)}", size="xs", color=MUTED, wrap=True))
    more = len(data["picks"]) - MAX_PICKS
    if more > 0:
        contents.append(text(f"另有 {more} 檔候選，請見網頁。", size="xs", color=ACCENT, wrap=True))
    if TITLE != "明日強勢候選":
        contents.append(text("⏰ " + PREVIEW_NOTE, size="xs", color=ACCENT, wrap=True))
    contents.append(text("⚠️ 規則選股的觀察名單，非投資建議，請自行控管風險。", size="xxs", color=MUTED, wrap=True))
    return {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "paddingAll": "18px", "contents": contents},
        "footer": {
            "type": "box", "layout": "vertical", "paddingAll": "12px",
            "contents": [{"type": "button", "style": "secondary", "height": "sm",
                          "action": {"type": "uri", "label": "打開妖股雷達", "uri": SITE_URL}}],
        },
    }


def build_flex(data):
    picks = data["picks"][:MAX_PICKS]
    if not picks:
        bubble = summary_bubble(data)
        bubble["body"]["contents"][:0] = [
            text(f"{TITLE} · {data['trade_date']}", size="xs", color=MUTED),
            text("今天沒有符合條件的股票", size="lg", weight="bold", color=INK, wrap=True),
            text("條件刻意設得嚴格，沒有好機會時寧可空手。", size="xs", color=MUTED, wrap=True),
            {"type": "separator"},
        ]
        top = top3_bubble(data) if TITLE == "明日強勢候選" else None
        if top:
            return {"type": "flex", "altText": f"🎯 明日精選 {data['trade_date']}｜明日強勢候選：今天沒有符合條件的股票",
                    "contents": {"type": "carousel", "contents": [top, bubble]}}
        return {"type": "flex", "altText": f"{TITLE} {data['trade_date']}：目前沒有符合條件的股票",
                "contents": bubble}
    names = "、".join(p["名稱"] for p in picks)
    bubbles = [stock_bubble(p, i, len(picks), data["trade_date"]) for i, p in enumerate(picks, 1)]
    bubbles.append(summary_bubble(data))
    top = top3_bubble(data) if TITLE == "明日強勢候選" else None
    if top:
        bubbles.insert(0, top)
        names = "精選 " + "、".join(p["名稱"] for p in data["revenue"]["top3"]["picks"]) + "｜候選 " + names
    return {"type": "flex", "altText": f"{ICON} {TITLE} {data['trade_date']}：{names}"[:400],
            "contents": {"type": "carousel", "contents": bubbles}}


# ---------------------------------------------------------------- 發送

def push(token, user_id, messages):
    """user_id 為 None 時群發給所有好友。成功回傳 None，失敗回傳 (HTTP 狀態碼, 錯誤內容)。"""
    if user_id:
        url, payload = "https://api.line.me/v2/bot/message/push", {"to": user_id, "messages": messages}
    else:
        url, payload = "https://api.line.me/v2/bot/message/broadcast", {"messages": messages}
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30):
            return None
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def quota_numbers(token):
    """(本月已用, 上限)；上限為 None 代表無上限；查不到回傳 None。"""
    def get(path):
        req = urllib.request.Request(f"https://api.line.me/v2/bot/message/{path}",
                                     headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    try:
        limit = get("quota")
        return get("quota/consumption")["totalUsage"], (limit.get("value") if limit.get("type") == "limited" else None)
    except Exception:
        return None


def owner_alerts(token, owner_id):
    """只傳給擁有者（LINE_USER_ID）的提醒：LINE 額度快用完、cron-job.org 用的 GitHub 金鑰快到期。
    以標記檔避免重複提醒。"""
    if not owner_id:
        return
    today = dt.date.today()
    alerts = []
    q = quota_numbers(token)
    if q and q[1]:
        left = q[1] - q[0]
        for level in (10, 30):
            marker = os.path.join(CACHE_DIR, f"alert_quota_{today:%Y%m}_{level}")
            if left < level and not os.path.exists(marker):
                alerts.append((marker, f"⚠️ LINE 本月額度只剩 {left} 則（上限 {q[1]}）。群發依人數計算，"
                                       "額度用完後當月剩下的推播會失敗，可考慮減少好友人數或升級方案。"))
                break
    expires = os.environ.get("CRON_TOKEN_EXPIRES", "").strip()
    if expires:
        try:
            days_left = (dt.date.fromisoformat(expires) - today).days
        except ValueError:
            days_left = None
        marker = os.path.join(CACHE_DIR, f"alert_token_{today.isocalendar()[0]}w{today.isocalendar()[1]}")
        if days_left is not None and days_left <= 30 and not os.path.exists(marker):
            alerts.append((marker, f"🔑 cron-job.org 用的 GitHub 金鑰（cron-job-yaogu）將在 {expires} 到期"
                                   f"（剩 {days_left} 天）。請到 GitHub 重新產生，並更新兩個 cron-job.org 工作的 Authorization。"))
    for marker, msg in alerts:
        if push(token, owner_id, [{"type": "text", "text": msg}]) is None:
            os.makedirs(CACHE_DIR, exist_ok=True)
            open(marker, "w").close()
            print(f"已提醒擁有者：{msg[:30]}…")


def quota_report(token):
    """本月已用的訊息額度（群發依人數計算）。查不到時回傳 None。"""
    def get(path):
        req = urllib.request.Request(f"https://api.line.me/v2/bot/message/{path}",
                                     headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    try:
        limit = get("quota")
        used = get("quota/consumption")["totalUsage"]
        cap = limit.get("value") if limit.get("type") == "limited" else None
        return f"本月已用 {used} 則" + (f"／上限 {cap} 則（剩 {cap - used} 則）" if cap else "（無上限）")
    except Exception as e:
        return f"查詢額度失敗：{e}"


# ---------------------------------------------------------------- 隔日沖（12:30 盤中推播）

def build_overnight_flex(data):
    picks = data.get("overnight") or []
    live = data.get("live") or {}
    hhmm = (live.get("time") or "")[:5]
    bt = (data.get("overnight_backtest") or {}).get("plan")
    rows = []
    for i, p in enumerate(picks, 1):
        rows.append({"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            text(f"{i}", size="xs", color=MUTED, flex=1),
            text(f"{'⭐' if p.get('推薦') else ''}{p['名稱']} {p['代號']}", size="sm",
                 color=ACCENT if p.get("推薦") else INK, weight="bold" if p.get("推薦") else "regular", flex=6),
            text(f"{p['漲跌%']:+.1f}%", size="sm", weight="bold", color=UP, flex=3, align="end"),
            text(f"{p['現價']:g}", size="xs", color=MUTED, flex=3, align="end"),
            text(f"{p['限價賣出']:g}" if p.get("限價賣出") else "—", size="xs", color=ACCENT, flex=3, align="end"),
            text("漲停" if p["已漲停"] else "—", size="xxs", color=ACCENT if p["已漲停"] else MUTED, flex=2, align="end"),
        ]})
    body = [
        text("收盤前買進。明天掛「+2%賣」價格的限價單，盤中碰到就成交、沒成交收盤前賣"
             "（2026/10 起實際紀錄勝率約 75%，比開盤直接賣穩定；開盤直接賣可當備案）。已漲停的委買排隊中，可能買不到。"
             "⭐推薦＝強勢條件＋族群齊漲（同族群另有 ≥3 檔漲 5%），11 年回測平均 +1.1%、勝率 57%，其他約 -0.2%，資金有限時只買 ⭐；"
             "已漲停的排最後，排隊買到的多半是會被打開的，不建議追。", size="xs", color=MUTED, wrap=True),
        {"type": "separator"},
    ]
    weak = (data.get("panic") or {}).get("breadth")
    if weak is not None and weak < 30:
        body.insert(0, text(f"⚠️ 大盤偏弱（市場廣度 {weak}%）：這種環境隔日沖回測平均為負，建議暫停或只買 ⭐。",
                            size="xs", color=UP, weight="bold", wrap=True))
    if rows:
        body += [{"type": "box", "layout": "horizontal", "contents": [
            text("#", size="xxs", color=MUTED, flex=1), text("股票", size="xxs", color=MUTED, flex=6),
            text("漲幅", size="xxs", color=MUTED, flex=3, align="end"), text("現價", size="xxs", color=MUTED, flex=3, align="end"),
            text("+2%賣", size="xxs", color=MUTED, flex=3, align="end"),
            text("狀態", size="xxs", color=MUTED, flex=2, align="end")]}, *rows]
    else:
        body.append(text("目前沒有符合隔日沖條件的股票。", size="sm", color=INK, wrap=True))
    body += [{"type": "separator"},
             text((f"📊 2 年回測：勝率 {bt['win']}%、每筆平均 {bt['avg']:+.2f}%（{bt['trades']} 筆，已扣成本）。" if bt else "")
                  + "優勢存在但不大，請控制資金。", size="xxs", color=MUTED, wrap=True),
             text("⚠️ 規則選股的觀察名單，非投資建議。", size="xxs", color=MUTED, wrap=True)]
    names = "、".join(p["名稱"] for p in picks[:5]) or "目前沒有符合條件的股票"
    return {"type": "flex", "altText": f"⚡ 隔日沖候選 {hhmm}：{names}"[:400], "contents": {
        "type": "bubble", "size": "giga",
        "header": {"type": "box", "layout": "vertical", "backgroundColor": INK, "paddingAll": "16px", "spacing": "xs",
                   "contents": [text(f"隔日沖候選 · {data['trade_date'][5:].replace('-', '/')} {hhmm} 盤中", size="xxs", color="#BDB8AE"),
                                text("⚡ 收盤前買、明天掛 +2% 限價賣", size="lg", weight="bold", color="#FFFFFF"),
                                text("盤中漲到 +7% 以上、接近或突破 60 日高", size="xs", color="#FDBA74")]},
        "body": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "16px", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "paddingAll": "12px", "contents": [
            {"type": "button", "style": "primary", "color": ACCENT, "height": "sm",
             "action": {"type": "uri", "label": "看完整名單與理由", "uri": f"{SITE_URL}#overnight"}}]},
    }}


def build_overnight_text(data):
    picks = data.get("overnight") or []
    hhmm = ((data.get("live") or {}).get("time") or "")[:5]
    lines = [f"⚡ 隔日沖候選｜{data['trade_date']} {hhmm} 盤中",
             "收盤前買進；明天掛「+2%賣」限價，沒成交收盤前賣（開盤直接賣為備案）。", ""]
    lines += [f"{i}. {'⭐' if p.get('推薦') else ''}{p['名稱']} {p['代號']}  {p['漲跌%']:+.1f}%  現價 {p['現價']:g}"
              f"{'  +2%賣 ' + format(p['限價賣出'], 'g') if p.get('限價賣出') else ''}{'（已漲停）' if p['已漲停'] else ''}"
              for i, p in enumerate(picks, 1)] or ["目前沒有符合條件的股票。"]
    lines += ["", f"完整名單：{SITE_URL}#overnight"]
    return "\n".join(lines)


# ---------------------------------------------------------------- 營收動能（每月換股日推播一次）

def dip_due(data):
    """0050 今天收盤第一次跌到新的回檔級距（5%、10%…），收盤後推播一次。"""
    e = data.get("etf") or {}
    d = e.get("dip") or {}
    return bool(d.get("new") and e.get("date") == data["trade_date"])


def build_dip_flex(data):
    e = data["etf"]
    d = e["dip"]
    strong = d["level"] >= d["strong"]
    color = UP if strong else ACCENT
    stats = {x["level"]: x for x in d["stats"]}
    me, base = stats.get(min(d["level"], 20)) or {}, stats[None]
    rows = [level_row(f"回檔 {x['level']}%", f"{x['price']:g}", ("✓ 已到" if x["hit"] else x["label"]),
                      UP if x["level"] >= d["strong"] else ACCENT, MUTED if x["hit"] else None) for x in d["prices"]]
    contents = [
        text(f"0050 回檔通知 · {data['trade_date']}", size="xs", color=MUTED),
        text(f"{'🔥 強力買進' if strong else '🟠 買進'}", size="xl", weight="bold", color=color),
        text(f"0050 收盤 {e['close']:g}，距離近一年高點 {d['high']:g}（{d['high_date']}）回檔 {-d['dd']:.1f}%，"
             f"已達 {d['level']}% 級距。", size="sm", color=INK, wrap=True),
        {"type": "separator"},
        text("各級距價位（高點往下每 5%）", size="xs", color=MUTED),
        {"type": "box", "layout": "vertical", "backgroundColor": SOFT, "cornerRadius": "8px", "contents": rows},
    ]
    h = me.get("h250")
    if h:
        contents.append(text(
            f"{d['from'][:4]} 年以來回檔 {min(d['level'], 20)}% 時買進：一年後平均 {h['avg']:+.1f}%、賺錢機率 {h['win']}%"
            f"（{h['n']} 次）；任意一天買為 {base['h250']['avg']:+.1f}%、{base['h250']['win']}%。",
            size="xs", color=INK, wrap=True))
    contents.append(text("再多跌 5% 會再通知一次；創新高後重新計算。⚠️ 非投資建議。", size="xxs", color=MUTED, wrap=True))
    bubble = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "paddingAll": "18px", "contents": contents},
        "footer": {"type": "box", "layout": "vertical", "paddingAll": "12px",
                   "contents": [{"type": "button", "style": "secondary", "height": "sm",
                                 "action": {"type": "uri", "label": "打開 ETF 專區", "uri": SITE_URL}}]},
    }
    return {"type": "flex", "altText": f"{'🔥 強力買進' if strong else '🟠 買進'}：0050 回檔 {-d['dd']:.1f}%（收盤 {e['close']:g}）",
            "contents": bubble}


def build_dip_text(data):
    e, d = data["etf"], data["etf"]["dip"]
    return (f"{'🔥 強力買進' if d['level'] >= d['strong'] else '🟠 買進'}｜0050 回檔通知 {data['trade_date']}\n"
            f"收盤 {e['close']:g}，距近一年高點 {d['high']:g} 回檔 {-d['dd']:.1f}%（{d['level']}% 級距）\n"
            + "\n".join(f"回檔 {x['level']}%：{x['price']:g}{' ✓' if x['hit'] else ''}" for x in d["prices"]))


def panic_due(data):
    """今天收盤出現股災反彈訊號（同一天 ≥ 10 檔大跌後漲停、市場廣度 < 30%）。"""
    p = data.get("panic") or {}
    return bool(p.get("active") and p.get("list"))


def build_panic_text(data):
    p, R = data["panic"], data["panic"]["research"]
    names = "、".join(f"{x['名稱']}{x['代號']}" for x in p["list"][:15])
    more = f" 等 {p['count']} 檔" if p["count"] > 15 else ""
    return (f"🚨 股災反彈訊號｜{data['trade_date']}\n"
            f"市場廣度只剩 {p['breadth']}%（流動股站上月線的比例），但今天有 {p['count']} 檔近 5 日大跌的股票收漲停，"
            f"代表恐慌賣壓可能結束。\n\n"
            f"【做法】明天開盤買進（建議分散多檔、平均分配），持有 {p['rules']['hold']} 個交易日收盤賣出。\n"
            f"【名單】{names}{more}\n\n"
            f"📊 11 年回測（{R['period']}）只出現 8 個事件日：平均 +{R['test']['avg']:.1f}%～+{R['train']['avg']:.1f}%、"
            f"勝率 {R['train']['win']}%～{R['test']['win']}%，每次事件都賺錢。樣本很少，不保證下次，請控制資金。\n"
            f"完整名單：{SITE_URL}")


def dipbuy_due(data):
    """今天收盤市場廣度 < 20%，出現抄底名單（strategy.DIP_BUY）。"""
    p = data.get("dip_buy") or {}
    return bool(p.get("active") and p.get("list"))


def build_dipbuy_text(data):
    p, R, r = data["dip_buy"], data["dip_buy"]["research"], data["dip_buy"]["rules"]
    lst = [x for x in p["list"] if not x["處置"]]
    names = "、".join(f"{x['名稱']}{x['代號']}({x['距高點%']:.0f}%)" for x in lst[:20])
    more = f" 等 {len(lst)} 檔" if len(lst) > 20 else ""
    return (f"🎣 抄底名單｜{data['trade_date']}\n"
            f"市場廣度只剩 {p['breadth']}%（均量 500 張以上的股票站上月線的比例 < {r['breadth'] * 100:.0f}%），全市場恐慌。\n\n"
            f"【做法】明天開盤買進：優先從跌 40% 以上的股票中平均分散挑 10 檔以上（不要只挑跌最深的幾檔），持有 {r['hold']} 個交易日收盤賣，"
            f"跌破進場價 -{r['stop']}% 停損。只買幾檔效果明顯變差。\n"
            f"【名單】（括號為距 60 日高點跌幅）{names}{more}\n\n"
            f"📊 11 年回測 {R.get('days', R['events'])} 個訊號日（{R.get('waves', '–')} 波恐慌，常連續好幾週每天都有訊號）："
            f"每筆平均 +{R['train']['avg']:.1f}%～+{R['test']['avg']:.1f}%、勝率 {R['train']['win']:.0f}%～{R['test']['win']:.0f}%；"
            f"恐慌還沒結束時會連續停損（2015/7、2026/11）。請只用一部分資金，不要每天加碼。\n"
            f"完整名單：{SITE_URL}")


def revenue_due(data):
    """今天是營收動能換股日，且有名單。"""
    r = data.get("revenue")
    return bool(r and r.get("picks") and r.get("rebalance_date") == data["trade_date"])


def build_revenue_flex(data):
    r = data["revenue"]
    ym = f"{r['rev_month'][:4]}/{r['rev_month'][4:]}"
    rows = []
    for p in r["picks"]:
        rows.append({"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            text(f"{p['排名']}", size="xs", color=MUTED, flex=1),
            text(f"{p['名稱']} {p['代號']}", size="sm", color=INK, flex=6, wrap=False),
            text(f"年增 {p['營收年增%']:+.0f}%", size="xs", color=UP, flex=4, align="end"),
            text(f"{p['選股日收盤']:g}", size="xs", color=MUTED, flex=3, align="end"),
        ]})
    R = r["research"]
    return {
        "type": "flex",
        "altText": f"📊 營收動能 {r['rebalance_date']} 換股：" + "、".join(p["名稱"] for p in r["picks"][:5]) + "…",
        "contents": {
            "type": "bubble", "size": "giga",
            "header": {"type": "box", "layout": "vertical", "backgroundColor": INK, "paddingAll": "16px", "spacing": "xs",
                       "contents": [
                           text(f"營收動能 · {r['rebalance_date']} 換股", size="xxs", color="#BDB8AE"),
                           text(f"本月名單（{ym} 營收）", size="lg", weight="bold", color="#FFFFFF"),
                           text(f"{r['qualified']} 檔符合，依成交值取前 {len(r['picks'])} 檔", size="xs", color="#FDBA74"),
                       ]},
            "body": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "16px", "contents": [
                text("營收創 12 個月新高、年增 > 20%、股價站上季線。明天開盤平均分配資金買進，"
                     "持有約一個月（20 個交易日）到下次換股日。", size="xs", color=MUTED, wrap=True),
                {"type": "separator"},
                {"type": "box", "layout": "horizontal", "contents": [
                    text("#", size="xxs", color=MUTED, flex=1), text("股票", size="xxs", color=MUTED, flex=6),
                    text("營收年增", size="xxs", color=MUTED, flex=4, align="end"),
                    text("今日收盤", size="xxs", color=MUTED, flex=3, align="end")]},
                *rows,
                {"type": "separator"},
                text(f"📊 11 年研究：{R['beat']}/{R['months']} 個月贏過大盤，平均每月多 {R['excess']:+.2f}%；"
                     f"大跌月一樣會跌（最差 {R['worst']}%），請控制資金比例。", size="xxs", color=MUTED, wrap=True),
            ]},
            "footer": {"type": "box", "layout": "vertical", "paddingAll": "12px", "contents": [
                {"type": "button", "style": "primary", "color": ACCENT, "height": "sm",
                 "action": {"type": "uri", "label": "看完整名單與理由", "uri": f"{SITE_URL}#rev"}}]},
        },
    }


def build_revenue_text(data):
    r = data["revenue"]
    lines = [f"📊 營收動能｜{r['rebalance_date']} 換股（{r['rev_month'][:4]}/{r['rev_month'][4:]} 營收）",
             "營收創 12 個月新高、年增 > 20%、站上季線，依成交值前 20。明天開盤平均買進、持有約一個月。", ""]
    lines += [f"{p['排名']}. {p['名稱']} {p['代號']}  年增 {p['營收年增%']:+.0f}%  收 {p['選股日收盤']:g}" for p in r["picks"]]
    lines += ["", f"完整名單：{SITE_URL}#rev"]
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description="把明日強勢候選（與每月營收動能名單）傳到 LINE")
    p.add_argument("--dry-run", action="store_true", help="印出內容，不發送")
    p.add_argument("--force", action="store_true", help="已發送過仍再發送")
    p.add_argument("--revenue-test", action="store_true", help="只發送本期營收動能名單（測試用，不論是否為換股日）")
    args = p.parse_args()

    with open(LATEST, encoding="utf-8") as fh:
        data = json.load(fh)
    global TITLE, ICON, BY_LOCK
    BY_LOCK = (data.get("backtest") or {}).get("by_lock")
    live = data.get("live")
    preview = bool(live and not live.get("final"))
    if preview:
        TITLE, ICON = f"盤中預覽 {live['time'][:5]}", "⏰"
    texts = build_texts(data)
    flex = build_flex(data)
    rev_due = not preview and (revenue_due(data) or (args.revenue_test and bool((data.get("revenue") or {}).get("picks"))))
    if args.dry_run:
        print("\n\n========== 下一個對話框 ==========\n\n".join(texts))
        print("\n\n========== Flex JSON ==========\n")
        print(json.dumps(flex, ensure_ascii=False, indent=1))
        if data.get("revenue"):
            print("\n\n========== 營收動能（換股日才會發送）==========\n")
            print(build_revenue_text(data))
        if dip_due(data):
            print("\n\n========== 0050 回檔通知 ==========\n")
            print(build_dip_text(data))
            print(json.dumps(build_dip_flex(data), ensure_ascii=False)[:300])
        return

    # 去掉貼上時可能多出的空白與換行
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    send_to = os.environ.get("LINE_SEND_TO", "all").strip() or "all"
    owner_id = os.environ.get("LINE_USER_ID", "").strip()
    user_id = owner_id if send_to == "me" else None
    if not token or (send_to == "me" and not user_id):
        print("尚未設定 LINE_CHANNEL_ACCESS_TOKEN（或 LINE_SEND_TO=me 時的 LINE_USER_ID），略過 LINE 通知")
        return
    try:
        owner_alerts(token, owner_id)
    except Exception as e:
        print(f"擁有者提醒失敗：{e}")

    # 盤中預覽與收盤後的正式名單分開記錄，各自一天只發一次
    marker = os.path.join(CACHE_DIR, f"line_{'preview' if preview else 'sent'}_{data['trade_date'].replace('-', '')}")
    rev_marker = os.path.join(CACHE_DIR, f"line_rev_sent_{data['trade_date'].replace('-', '')}")
    send_picks = not args.revenue_test and (args.force or not os.path.exists(marker))
    send_rev = rev_due and (args.force or args.revenue_test or not os.path.exists(rev_marker))
    dip_marker = os.path.join(CACHE_DIR, f"line_dip_sent_{data['trade_date'].replace('-', '')}")
    panic_marker = os.path.join(CACHE_DIR, f"line_panic_sent_{data['trade_date'].replace('-', '')}")
    dipbuy_marker = os.path.join(CACHE_DIR, f"line_dipbuy_sent_{data['trade_date'].replace('-', '')}")
    send_dipbuy = not preview and not args.revenue_test and dipbuy_due(data) and (args.force or not os.path.exists(dipbuy_marker))
    send_panic = not preview and not args.revenue_test and panic_due(data) and (args.force or not os.path.exists(panic_marker))
    send_dip = not preview and not args.revenue_test and dip_due(data) and (args.force or not os.path.exists(dip_marker))
    if not send_picks and not send_rev and not send_dip and not send_panic and not send_dipbuy:
        print(f"{data['trade_date']} 已發送過，略過")
        return

    # 同一次推播最多 5 則訊息，只算 1 則額度；中午（盤中）推隔日沖，收盤後推明日強勢候選
    main_msg = build_overnight_flex(data) if preview else flex
    messages = ([main_msg] if send_picks else []) + ([build_revenue_flex(data)] if send_rev else []) \
        + ([build_dip_flex(data)] if send_dip else []) \
        + ([{"type": "text", "text": build_panic_text(data)[:5000]}] if send_panic else []) \
        + ([{"type": "text", "text": build_dipbuy_text(data)[:5000]}] if send_dipbuy else [])
    err = push(token, user_id, messages)
    if err and err[0] == 400:
        # 卡片格式被拒絕時改傳純文字，確保一定收得到
        print(f"Flex 卡片被拒絕（{err[1]}），改傳純文字")
        top = (data.get("revenue") or {}).get("top3") or {}
        top_text = [f"🎯 明日精選 3 檔（{'今天 14:00～14:30 盤後定價買' if after_hours_open() else '明天開盤買'}、持有 {top.get('hold', 20)} 天）\n" + "\n".join(
            f"{p['排名']}. {p['名稱']} {p['代號']}  收 {p['收盤']:g}  營收年增 {p['營收年增%']:+.0f}%" for p in top["picks"])
            ] if top.get("picks") and not preview else []
        main_text = [build_overnight_text(data)] if preview else (top_text + texts)[:4]
        fallback = (main_text if send_picks else []) + ([build_revenue_text(data)] if send_rev else []) \
            + ([build_dip_text(data)] if send_dip else []) + ([build_panic_text(data)] if send_panic else []) \
            + ([build_dipbuy_text(data)] if send_dipbuy else [])
        fallback = fallback[:4] + fallback[-1:] if len(fallback) > 5 else fallback  # 一次最多 5 則，保留最後的通知
        err = push(token, user_id, [{"type": "text", "text": t[:5000]} for t in fallback])
    if err:
        sys.exit(f"LINE 發送失敗：HTTP {err[0]} {err[1]}")

    os.makedirs(CACHE_DIR, exist_ok=True)
    if send_picks:
        open(marker, "w").close()
        if preview:
            print(f"已傳送 {data['trade_date']} 隔日沖候選（{len(data.get('overnight') or [])} 檔）到 LINE")
        else:
            print(f"已傳送 {data['trade_date']} 明日強勢候選（{len(data['picks'])} 檔）到 LINE")
    if send_rev:
        if not args.revenue_test:  # 測試發送不記錄，換股日當天仍會正式發送
            open(rev_marker, "w").close()
        print(f"已傳送 {data['revenue']['rebalance_date']} 營收動能名單（{len(data['revenue']['picks'])} 檔）到 LINE")
    if send_panic:
        open(panic_marker, "w").close()
        print(f"已傳送股災反彈訊號（{data['panic']['count']} 檔）到 LINE")
    if send_dipbuy:
        open(dipbuy_marker, "w").close()
        print(f"已傳送抄底名單（{len(data['dip_buy']['list'])} 檔）到 LINE")
    if send_dip:
        open(dip_marker, "w").close()
        print(f"已傳送 0050 回檔 {data['etf']['dip']['level']}% 通知到 LINE")
    print(f"發送對象：{'只有自己' if user_id else '所有好友（群發）'}；{quota_report(token)}")


if __name__ == "__main__":
    main()
