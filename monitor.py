"""ゴールド監視（通知のみ・自動売買はしない）

5分ごとにlaunchdから起動され、以下を確認してMacに通知する。
  1. 1時間足のトレンド方向（20EMA と 50EMA）
  2. 5分足で、トレンド方向の戻り（直近高安・キリ番・1h 20EMA）に触れて反発したか
  3. 3,800 などの重要ラインの上抜け・下抜け（1時間足の終値で判定）
データ: Yahoo Finance の金先物 GC=F（遅延あり・MT5のXAUUSDとは数ドル〜数十ドルずれる）
"""
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yfinance as yf

# ===== 設定 =====
SYMBOL = "GC=F"
RISK_YEN = 5000              # 1回の許容損失（円）。口座残高×リスク%に合わせて変える
STOP_BUFFER = 1.5            # 損切りは直近高値(安値)から何ドル外に置くか
TOUCH_TOL = 3.0              # レベルに「触れた」とみなす距離（ドル）
MAX_STOP = 10.0              # 損切り幅がこれより広い候補は出さない（ドル）
COOLDOWN_MIN = 30            # 一度通知したら、この分数は次の候補を出さない
ROUND_STEP = 25              # キリ番の間隔（3775, 3800, 3825 ...）
KEY_LEVELS = [3800]          # 上抜け・下抜けを知らせるライン
SIGNAL_HOURS = (time(16, 0), time(2, 0))   # 売買シグナルを出す時間帯（JST, 夕方〜深夜2時）
BLACKOUTS = [                # 指標前後はシグナルを止める（JST）
    ("2026-12-10 02:00", "2026-12-10 06:00", "FOMC"),
    ("2026-12-10 21:00", "2026-12-11 00:00", "米CPI"),
]
EVENT_IMPACTS = {"High"}     # 通知する指標の重要度（"Medium" を足すと中程度も対象）
EVENT_COUNTRIES = {"USD"}    # 対象の国
EVENT_NOTICE_MIN = 30        # 指標の何分前に通知するか
EVENT_STOP_MIN = 30          # 指標の前後何分はシグナルを止めるか
MORNING_SUMMARY = time(9, 0) # この時刻以降の最初の実行で、その日の指標一覧を送る
# ================

JST = ZoneInfo("Asia/Tokyo")
BASE = Path(__file__).resolve().parent
STATE = BASE / "state.json"
LOG = BASE / "signals.log"


def notify(title, msg):
    topic = os.environ.get("NTFY_TOPIC")
    if topic:  # クラウド: スマホのntfyアプリへ
        body = json.dumps({"topic": topic, "title": title, "message": msg, "priority": 4}).encode()
        req = urllib.request.Request("https://ntfy.sh", data=body, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15)
    else:      # Mac: 画面右上の通知
        script = f'display notification {json.dumps(msg)} with title {json.dumps(title)} sound name "Glass"'
        subprocess.run(["osascript", "-e", script], check=False)
    with LOG.open("a") as f:
        f.write(f"{datetime.now(JST):%Y-%m-%d %H:%M} | {title} | {msg}\n")


def market_open(now):
    # 金先物の休場: 土曜7:00 〜 月曜8:00（JST・冬時間）
    wd, t = now.weekday(), now.time()
    if wd == 5 and t >= time(7, 0) or wd == 6 or wd == 0 and t < time(8, 0):
        return False
    return True


def in_signal_hours(now):
    s, e = SIGNAL_HOURS
    t = now.time()
    return t >= s or t < e


def blackout(now):
    for a, b, name in BLACKOUTS:
        if datetime.fromisoformat(a).replace(tzinfo=JST) <= now < datetime.fromisoformat(b).replace(tzinfo=JST):
            return name
    return None


CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
JA = {"CPI": "消費者物価指数(CPI)", "Core CPI": "コアCPI", "PPI": "生産者物価指数(PPI)",
      "Core PPI": "コアPPI", "Non-Farm Employment Change": "雇用統計(NFP)",
      "Unemployment Rate": "失業率", "Average Hourly Earnings": "平均時給",
      "Federal Funds Rate": "FOMC政策金利", "FOMC Statement": "FOMC声明",
      "FOMC Press Conference": "FOMC会見", "FOMC Economic Projections": "FOMC経済見通し",
      "FOMC Meeting Minutes": "FOMC議事録", "Retail Sales": "小売売上高",
      "Core Retail Sales": "コア小売売上高", "Advance GDP": "GDP速報値", "Prelim GDP": "GDP改定値",
      "Final GDP": "GDP確報値", "Core PCE Price Index": "コアPCE", "ISM Manufacturing PMI": "ISM製造業",
      "ISM Services PMI": "ISM非製造業", "JOLTS Job Openings": "JOLTS求人",
      "Unemployment Claims": "新規失業保険申請", "ADP Non-Farm Employment Change": "ADP雇用",
      "Fed Chair": "FRB議長"}


def ja(title):
    base = title.replace(" m/m", "").replace(" y/y", "").replace(" q/q", "")
    for k, v in JA.items():
        if base == k or base.startswith(k + " "):
            return v
    return base


def events(state, now):
    """今週の重要指標を [(JST時刻, [名前...])] で返す。6時間ごとに取り直す"""
    cal = state.get("calendar")
    retry = state.get("calendar_retry")
    stale = not cal or now - datetime.fromisoformat(cal["fetched"]) > timedelta(hours=6)
    if stale and (not retry or now >= datetime.fromisoformat(retry)):
        try:
            req = urllib.request.Request(CAL_URL, headers={"User-Agent": "Mozilla/5.0"})
            raw = json.load(urllib.request.urlopen(req, timeout=15))
            ev = [(e["date"], e["title"]) for e in raw
                  if e.get("country") in EVENT_COUNTRIES and e.get("impact") in EVENT_IMPACTS]
            cal = {"fetched": now.isoformat(), "events": ev}
            state["calendar"] = cal
        except Exception as e:
            print(f"calendar error: {e}", file=sys.stderr)
            state["calendar_retry"] = (now + timedelta(minutes=30)).isoformat()
            if not cal:
                return []
    grouped = {}
    for d, t in cal["events"]:
        names = grouped.setdefault(datetime.fromisoformat(d).astimezone(JST), [])
        if ja(t) not in names:
            names.append(ja(t))
    return sorted(grouped.items())


def event_alerts(state, now, evs):
    # 朝のまとめ（その日の9:00〜翌9:00）
    day = (now - timedelta(hours=9)).date().isoformat()
    if now.time() >= MORNING_SUMMARY and state.get("summary_day") != day:
        start = now.replace(hour=9, minute=0, second=0, microsecond=0)
        today = [(t, n) for t, n in evs if start <= t < start + timedelta(days=1)]
        if today:
            notify("今日の重要指標", " / ".join(
                f"{t:%H:%M}{'' if t.date() == now.date() else f'（{t.day}日）'} {'・'.join(n)}" for t, n in today))
        state["summary_day"] = day
    # 直前の通知
    sent = state.setdefault("event_sent", [])
    for t, names in evs:
        key = t.isoformat()
        if t - timedelta(minutes=EVENT_NOTICE_MIN) <= now < t and key not in sent:
            mins = int((t - now).total_seconds() // 60)
            notify(f"まもなく指標（{t:%H:%M}）", f"約{mins}分後: {'・'.join(names)}。前後{EVENT_STOP_MIN}分はシグナルを止めます")
            sent.append(key)
    state["event_sent"] = sent[-50:]


def event_blackout(now, evs):
    for t, names in evs:
        if t - timedelta(minutes=EVENT_STOP_MIN) <= now < t + timedelta(minutes=EVENT_STOP_MIN):
            return names[0]
    return None


def get(interval, period):
    d = yf.download(SYMBOL, interval=interval, period=period, progress=False, auto_adjust=False)
    d.columns = d.columns.get_level_values(0)
    d.index = d.index.tz_convert(JST)
    return d


def usdjpy():
    try:
        d = yf.download("JPY=X", interval="1d", period="5d", progress=False, auto_adjust=False)
        return float(d["Close"].iloc[-1].iloc[0])
    except Exception:
        return 150.0


def lot_for(width, rate):
    # 1ロット = 100oz → 1ドル動くと 100ドル
    lot = RISK_YEN / (width * 100 * rate)
    return max(0.01, round(lot - 0.005, 2))  # 切り捨て


def main():
    now = datetime.now(JST)
    if not market_open(now):
        return
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    evs = events(state, now)
    event_alerts(state, now, evs)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))

    h = get("1h", "15d")
    m = get("5m", "2d")
    if len(h) < 60 or len(m) < 40:
        return
    # 確定足だけ使う（最後の足は形成中なので除く）
    h, m = h.iloc[:-1], m.iloc[:-1]

    ema20 = h["Close"].ewm(span=20).mean()
    ema50 = h["Close"].ewm(span=50).mean()
    c1 = h["Close"].iloc[-1]
    if ema20.iloc[-1] > ema50.iloc[-1] and c1 > ema50.iloc[-1]:
        trend = "up"
    elif ema20.iloc[-1] < ema50.iloc[-1] and c1 < ema50.iloc[-1]:
        trend = "down"
    else:
        trend = "none"

    # --- 重要ラインの上抜け・下抜け（1時間足終値） ---
    for lv in KEY_LEVELS:
        side = "above" if c1 > lv else "below"
        key = f"level_{lv}"
        if state.get(key) and state[key] != side:
            word = "上抜け" if side == "above" else "下抜け"
            notify(f"ゴールド {lv} {word}", f"1時間足の終値 {c1:.1f}（トレンド: {trend}）")
        state[key] = side

    # --- 売買シグナル（5分足） ---
    ev = blackout(now) or event_blackout(now, evs)
    if ev:
        if state.get("blackout_notified") != ev and blackout(now):  # 指標の停止は直前通知で知らせ済み
            notify("ゴールド 監視停止中", f"{ev}の前後のため、シグナルを止めています")
            state["blackout_notified"] = ev
    elif in_signal_hours(now) and trend != "none":
        bar = m.iloc[-1]
        bar_id = str(m.index[-1])
        prior = m.iloc[-37:-1]          # 直前3時間分
        o, hi, lo, c = bar["Open"], bar["High"], bar["Low"], bar["Close"]
        body = abs(c - o)
        e20h = ema20.iloc[-1]
        sig = None
        if trend == "down":
            levels = {"直近高値": prior["High"].max(),
                      "キリ番": round(hi / ROUND_STEP) * ROUND_STEP,
                      "1h 20EMA": e20h}
            touched = [n for n, lv in levels.items() if abs(hi - lv) <= TOUCH_TOL or (hi > lv > c)]
            upper_wick = hi - max(o, c)
            is_peak = hi >= prior["High"].iloc[-6:].max()   # 戻りの天井をつけた足か
            if touched and is_peak and c < o and upper_wick >= body * 0.8:
                stop = hi + STOP_BUFFER
                sig = ("売り", touched, stop, stop - c)
        else:
            levels = {"直近安値": prior["Low"].min(),
                      "キリ番": round(lo / ROUND_STEP) * ROUND_STEP,
                      "1h 20EMA": e20h}
            touched = [n for n, lv in levels.items() if abs(lo - lv) <= TOUCH_TOL or (lo < lv < c)]
            lower_wick = min(o, c) - lo
            is_trough = lo <= prior["Low"].iloc[-6:].min()  # 押しの底をつけた足か
            if touched and is_trough and c > o and lower_wick >= body * 0.8:
                stop = lo - STOP_BUFFER
                sig = ("買い", touched, stop, c - stop)

        last_t = state.get("last_signal_time")
        cooling = last_t and m.index[-1] - datetime.fromisoformat(last_t) < timedelta(minutes=COOLDOWN_MIN)
        if sig and sig[3] <= MAX_STOP and not cooling and state.get("last_signal_bar") != bar_id:
            side, touched, stop, width = sig
            lot = lot_for(width, usdjpy())
            notify(f"ゴールド {side}候補（{'下落' if trend == 'down' else '上昇'}トレンド）",
                   f"現在 {c:.1f} / 反発: {'・'.join(touched)} / 損切り {stop:.1f}（幅 ${width:.1f}）"
                   f" / {RISK_YEN}円リスクなら {lot}ロット")
            state["last_signal_bar"] = bar_id
            state["last_signal_time"] = m.index[-1].isoformat()

    if not ev:
        state.pop("blackout_notified", None)
    state["last_run"] = now.isoformat(timespec="minutes")
    state["trend"] = trend
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # 失敗しても次の5分で再実行される
        print(f"{datetime.now(JST)} error: {e}", file=sys.stderr)
