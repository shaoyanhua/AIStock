#!/usr/bin/env python3
"""
股票智能监控 — 本地代理服务器
用法: python server.py
然后浏览器访问 http://localhost:8080

功能:
- 提供静态文件服务 (index.html)
- 从新浪财经获取 A 股实时行情
- 将真实行情数据注入 AI Prompt，发给 DeepSeek 分析
- 跟踪 10 分钟内价格走势
"""

import http.server
import json
import ssl
import urllib.request
import urllib.error
import os
import sys
import io
import re
import time
import threading
from pathlib import Path

# 修复 Windows 下 GBK 编码问题
if sys.platform == 'win32':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

# ============ 配置 ============
PORT = int(os.environ.get("PORT", 8080))
ROOT_DIR = Path(__file__).parent

def _load_dotenv():
    """加载 .env 文件（仅本地开发用，无第三方依赖）"""
    env_path = ROOT_DIR / ".env"
    if not env_path.exists():
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if key and key not in os.environ:
                os.environ[key] = val

_load_dotenv()

API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"

# 模型配置：快速版 (fast) 和强力版 (pro)
MODEL_CONFIG = {
    "fast": {
        "deepseek": "deepseek-v4-flash",
        "gemini": "gemini-3.1-flash-lite-preview",
    },
    "pro": {
        "deepseek": "deepseek-v4-pro",
        "gemini": "gemini-3.1-pro-preview",
    },
}
DEFAULT_TIER = "fast"

def get_gemini_url(model: str) -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"

# ============ 股票代码映射 ============
# {名称: (市场前缀, 代码)}
STOCK_MAP = {
    "中天科技": ("sh", "600522"),
    "宁德时代": ("sz", "300750"),
    "神州数码": ("sz", "000034"),
    "华工科技": ("sz", "000988"),
    "拓维信息": ("sz", "002261"),
    "华丰科技": ("sh", "688629"),
    "中科曙光": ("sh", "603019"),
    "海光信息": ("sh", "688041"),
}

# ============ 10 分钟价格历史缓存 ============
# { "sh600522": [(timestamp, price), ...] }
price_history = {}
history_lock = threading.Lock()

MAX_HISTORY_SECONDS = 600  # 10 分钟
CLEANUP_INTERVAL = 60      # 清理间隔


def resolve_stock(name_or_code: str) -> tuple:
    """将用户输入的股票名或代码解析为 (market, code, display_name)"""
    text = name_or_code.strip()
    # 直接匹配名称
    if text in STOCK_MAP:
        m, c = STOCK_MAP[text]
        return (m, c, text)
    # 纯数字 → 视为代码
    if re.match(r'^\d{6}$', text):
        code = text
        market = market_from_code(code)
        return (market, code, code)
    # 包含数字 → 提取6位代码
    m = re.search(r'(\d{6})', text)
    if m:
        code = m.group(1)
        market = market_from_code(code)
        name = text.replace(code, '').strip()
        return (market, code, name if name else code)
    # 兜底：直接用文本做名称去映射
    return ("sh", text, text)


def market_from_code(code: str) -> str:
    """根据代码推断市场：6开头→sh, 0/3开头→sz, 其他→sh"""
    if code.startswith(('6', '68')):
        return 'sh'
    elif code.startswith(('0', '3')):
        return 'sz'
    elif code.startswith(('4', '8')):
        return 'bj'
    return 'sh'


# ============ 新浪财经 API ============
def fetch_stock_realtime(market: str, code: str) -> dict | None:
    """
    从新浪财经获取 A 股实时行情。
    URL: http://hq.sinajs.cn/list=sh600522
    返回字段: 名称,开盘,昨收,现价,最高,最低,竞买,竞卖,成交量,成交额,...
    """
    from urllib.parse import quote
    url = f"http://hq.sinajs.cn/list={quote(market + code)}"
    req = urllib.request.Request(url, headers={
        "Referer": "https://finance.sina.com.cn",
        "User-Agent": "Mozilla/5.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("gbk", errors="replace")
    except Exception as e:
        print(f"    ✗ 新浪 API 失败: {e}", flush=True)
        return None

    # 解析 var hq_str_sh600522="字段1,字段2,..."
    m = re.search(r'"([^"]*)"', raw)
    if not m:
        # 可能为空（停牌等）
        if '""' in raw:
            return {"name": code, "suspended": True}
        return None

    fields = m.group(1).split(",")
    if len(fields) < 10:
        return None

    try:
        data = {
            "name":       fields[0].strip(),
            "open":       float(fields[1]) if fields[1] else 0,
            "prevClose":  float(fields[2]) if fields[2] else 0,
            "price":      float(fields[3]) if fields[3] else 0,
            "high":       float(fields[4]) if fields[4] else 0,
            "low":        float(fields[5]) if fields[5] else 0,
            "volume":     int(float(fields[8])) if fields[8] else 0,  # 股
            "amount":     float(fields[9]) if fields[9] else 0,        # 元
            "suspended":  False,
        }
    except (ValueError, IndexError):
        return None

    if data["price"] == 0:
        data["suspended"] = True

    # 计算涨跌
    if data["prevClose"] and data["prevClose"] > 0:
        data["change"] = round(data["price"] - data["prevClose"], 2)
        data["changePercent"] = round((data["change"] / data["prevClose"]) * 100, 2)
    else:
        data["change"] = 0
        data["changePercent"] = 0

    return data


# ============ 价格历史管理 ============
def add_price_record(market: str, code: str, price: float):
    """记录一个价格快照到 10 分钟历史缓存"""
    key = f"{market}{code}"
    now = time.time()
    with history_lock:
        if key not in price_history:
            price_history[key] = []
        price_history[key].append((now, price))
        # 清理过期记录
        cutoff = now - MAX_HISTORY_SECONDS
        price_history[key] = [(t, p) for t, p in price_history[key] if t >= cutoff]
        # 限制最大记录数
        if len(price_history[key]) > 200:
            price_history[key] = price_history[key][-200:]


def get_price_history(market: str, code: str) -> list:
    """获取某只股票的 10 分钟价格历史 [(timestamp, price), ...]"""
    key = f"{market}{code}"
    with history_lock:
        cutoff = time.time() - MAX_HISTORY_SECONDS
        records = price_history.get(key, [])
        return [(t, p) for t, p in records if t >= cutoff]


# ============ 联网搜索（DuckDuckGo）============
def search_stock_news(stock_name: str) -> list[str]:
    """搜索股票相关的最新新闻，返回摘要列表"""
    import html as html_mod
    results = []
    try:
        query = f"{stock_name} 股票 今日新闻"
        url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        # 解析搜索结果：提取标题、链接和摘要
        snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', raw, re.DOTALL)
        for snippet in snippets[:8]:
            text = html_mod.unescape(re.sub(r'<[^>]+>', '', snippet)).strip()
            if text:
                results.append(text)
        print(f"    ✓ DuckDuckGo 搜索 [{stock_name}]: 找到 {len(results)} 条结果", flush=True)
    except Exception as e:
        print(f"    ⚠ DuckDuckGo 搜索失败: {e}", flush=True)
    return results


# ============ 构建 AI Prompt ============
def build_prompt(stock_name: str, market: str, code: str,
                 realtime: dict | None, history: list,
                 news_results: list[str] | None = None) -> tuple:
    """构建发给 DeepSeek 的系统提示和用户提示。返回 (system_prompt, user_prompt)"""

    # --- 用户提示（含真实数据） ---
    data_lines = [f"以下是 A 股 [{stock_name}]（{market}{code}）的实时行情数据（来自新浪财经）："]
    if realtime and not realtime.get("suspended"):
        data_lines.append(f"- 当前价格：{realtime['price']:.2f} 元")
        data_lines.append(f"- 今日开盘：{realtime['open']:.2f} 元")
        data_lines.append(f"- 昨日收盘：{realtime['prevClose']:.2f} 元")
        data_lines.append(f"- 今日最高：{realtime['high']:.2f} 元")
        data_lines.append(f"- 今日最低：{realtime['low']:.2f} 元")
        data_lines.append(f"- 涨跌额：{realtime['change']:+.2f} 元")
        data_lines.append(f"- 涨跌幅：{realtime['changePercent']:+.2f}%")
        data_lines.append(f"- 成交量：{realtime['volume']:,} 股")
        data_lines.append(f"- 成交额：{realtime['amount']/10000:.2f} 万元" if realtime['amount'] < 1e8 else f"- 成交额：{realtime['amount']/100000000:.2f} 亿元")
    elif realtime and realtime.get("suspended"):
        data_lines.append("⚠️ 该股票当前处于停牌状态，无实时行情数据。")
    else:
        data_lines.append("⚠️ 暂时无法获取实时行情数据，请根据你的训练数据估算。")

    # 10 分钟走势
    if len(history) >= 2:
        data_lines.append(f"\n过去 10 分钟内采集到的价格快照（共 {len(history)} 个）：")
        for ts, p in history:
            t_str = time.strftime("%H:%M:%S", time.localtime(ts))
            data_lines.append(f"  {t_str} → ¥{p:.2f}")
        # 计算 10 分钟内涨跌
        first_p = history[0][1]
        last_p = history[-1][1]
        if first_p > 0:
            delta_10m = (last_p - first_p) / first_p * 100
            data_lines.append(f"10分钟内涨跌：{delta_10m:+.2f}%")
            if delta_10m <= -2:
                data_lines.append("⚡⚡⚡ 特别警告：10 分钟内跌幅已超过 2%！请高度重视！")
    else:
        data_lines.append("\n暂无 10 分钟历史数据，请根据当日涨跌幅判断趋势。")

    if realtime and not realtime.get("suspended"):
        price_str = f"当前价格 {realtime['price']:.2f} 元、涨跌幅 {realtime['changePercent']:+.2f}%"
    else:
        price_str = "当前价格和涨跌幅（数据暂缺）"

    if news_results:
        data_lines.append(f"\n以下是通过搜索引擎实时获取的 [{stock_name}] 最新相关消息：")
        for idx, news in enumerate(news_results, 1):
            data_lines.append(f"{idx}. {news}")
    else:
        data_lines.append(f"\n未能实时搜索到 [{stock_name}] 的最新消息，请根据你的训练数据分析。")

    data_lines.append(f"""
请根据以上实时行情数据和搜索到的消息新闻，进行分析推理。

请严格按照以下 Markdown 格式回复：

## 信号
从以下选项中选择一个输出：大买 / 买半仓 / 持有 / 观望 / 卖半仓 / 急卖

## 价格分析
基于{price_str}等技术指标的短线分析（50字以内）

## 10分钟走势判断
上涨/下跌/震荡，并说明原因

## 10分钟跌幅超2%警告
是 / 否

## 今日消息
- 消息1
- 消息2
- ……

## 分析推理
结合行情数据、消息面、技术面的综合分析（100-200字）

重要：如果实时数据显示 10 分钟内跌幅超过 2%，必须在回复最开头写：
> ⚠️⚠️⚠️ 紧急警告：10分钟内跌幅超过2%！⚠️⚠️⚠️""")

    user_prompt = "\n".join(data_lines)

    # --- 系统提示 ---
    system_prompt = """你是一个专业的 A 股短线分析师。用户会提供实时行情数据和股票名称。
你需要：
1. 基于真实行情数据判断短线趋势
2. 联网搜索该股票今天的最新消息和公告
3. 综合技术面和消息面给出交易信号：[大买/买半仓/持有/观望/卖半仓/急卖]
4. 严格遵守回复格式
如果你无法联网搜索，请根据提供的行情数据给出技术分析，并明确说明消息面分析基于训练数据。"""

    return system_prompt, user_prompt


def call_gemini(sys_prompt: str, user_prompt: str, model: str) -> str | None:
    """调用 Gemini API，返回响应文本或 None"""
    body = json.dumps({
        "system_instruction": {
            "parts": [{"text": sys_prompt}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [{"text": user_prompt}]
            }
        ],
        "tools": [
            {"google_search": {}}
        ]
    }, ensure_ascii=False).encode("utf-8")

    url = get_gemini_url(model)
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=125) as resp:
        result = json.loads(resp.read().decode("utf-8"))
        candidates = result.get("candidates", [{}])
        parts = candidates[0].get("content", {}).get("parts", [{}])
        return parts[0].get("text", "")


# ============ 虚拟交易账户 ============
# 信号 → (动作, 资金比例)
SIGNAL_MAP = {
    "大买":   ("buy",  0.40),
    "买半仓": ("buy",  0.20),
    "买":     ("buy",  0.10),
    "持有":   ("hold", 0),
    "观望":   ("hold", 0),
    "卖":     ("sell", 0.30),
    "卖半仓": ("sell", 0.50),
    "急卖":   ("sell", 1.00),
}

# 信号提取关键词（按优先级排序）
_SIGNAL_KEYWORDS = ["大买", "买半仓", "急卖", "卖半仓", "持有", "观望", "买", "卖"]


def extract_signal(ai_text: str) -> str:
    """从 AI 返回文本中提取交易信号。搜索顺序与前端 parseAiText 一致。"""
    if not ai_text or len(ai_text) < 5:
        return ""

    # 匹配: "信号：keyword" 或 行首独立出现的 keyword（不被模板指令干扰）
    patterns = [
        ("大买",   r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(大买)'),
        ("买半仓", r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(买半仓)'),
        ("买",     r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(?<![大])买(?![入半仓])'),
        ("急卖",   r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(急卖)'),
        ("卖半仓", r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(卖半仓)'),
        ("卖",     r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(?<![急])卖(?![出半仓])'),
        ("持有",   r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(持有)'),
        ("观望",   r'(?:信号\s*[：:]\s*|(?:^|\n)\s*[*#\s]*)(观望)'),
    ]

    for kw, pat in patterns:
        if re.search(pat, ai_text, re.MULTILINE):
            return kw

    # 兜底：最简单的子串搜索
    for kw in _SIGNAL_KEYWORDS:
        if kw in ai_text[:1000]:
            return kw
    return ""


def decide_auto_trade(ds_signal: str, gm_signal: str) -> dict | None:
    """
    根据 DeepSeek 和 Gemini 双信号决定自动交易动作。
    返回 None 表示不执行任何操作。

    规则：
    - 双方一致买入 → 取较激进的比例买入
    - 双方一致卖出 → 取较激进的比例卖出
    - 一方买入/一方中性 → 按买入方执行
    - 一方卖出/一方中性 → 按卖出方执行
    - 一方买一方卖（冲突）→ 不操作
    - 双方都中性 → 不操作
    """
    def _signal_type(sig: str) -> str:
        if not sig:
            return "none"
        action, _ = SIGNAL_MAP.get(sig, ("hold", 0))
        return action  # "buy", "sell", "hold"

    def _signal_ratio(sig: str) -> float:
        _, r = SIGNAL_MAP.get(sig, ("hold", 0))
        return r

    st_ds = _signal_type(ds_signal)
    st_gm = _signal_type(gm_signal)

    # 冲突：一方买一方卖 → 不做
    if (st_ds == "buy" and st_gm == "sell") or (st_ds == "sell" and st_gm == "buy"):
        return None

    # 收集所有非中性信号
    buy_signals = [s for s in (ds_signal, gm_signal) if _signal_type(s) == "buy"]
    sell_signals = [s for s in (ds_signal, gm_signal) if _signal_type(s) == "sell"]

    if buy_signals:
        # 取最激进（ratio 最大）的买入信号
        best = max(buy_signals, key=_signal_ratio)
        ratio = _signal_ratio(best)
        return {"action": "buy", "ratio": ratio, "signal": best,
                "ds_signal": ds_signal, "gm_signal": gm_signal}

    if sell_signals:
        best = max(sell_signals, key=_signal_ratio)
        ratio = _signal_ratio(best)
        return {"action": "sell", "ratio": ratio, "signal": best,
                "ds_signal": ds_signal, "gm_signal": gm_signal}

    # 双方中性
    return None


class TradingAccount:
    def __init__(self, initial_cash: float = 300000.0):
        self.initial_cash = initial_cash
        self.cash = initial_cash
        self.holdings: dict[str, dict] = {}  # code → {name, qty, avg_price, total_cost}
        self.trades: list[dict] = []
        self._lock = threading.Lock()

    def execute_signal(self, signal: str, code: str, market: str,
                       name: str, price: float, source: str,
                       ratio_multiplier: float = 1.0) -> dict:
        """根据信号文本执行交易，返回操作结果。ratio_multiplier 用于双方一致时加倍。"""
        if signal not in SIGNAL_MAP:
            return {"ok": False, "error": f"无法识别的信号: {signal}"}
        action, ratio = SIGNAL_MAP[signal]
        if action == "hold" or ratio == 0:
            return {"ok": True, "action": "hold", "message": f"信号 [{signal}] → 不操作"}

        ratio *= ratio_multiplier
        if ratio > 0.9:
            ratio = 0.9  # 最高用 90% 资金
        if action == "buy":
            return self._do_buy(ratio, code, market, name, price, signal, source)
        else:
            return self._do_sell(ratio, code, market, name, price, signal, source)

    def _do_buy(self, ratio: float, code: str, market: str,
                name: str, price: float, signal: str, source: str) -> dict:
        """买入：用可用现金的 ratio 比例买入，100 股整数倍"""
        budget = self.cash * ratio
        raw_qty = int(budget / price / 100) * 100
        if raw_qty < 100:
            raw_qty = 100
        cost = raw_qty * price
        if cost > self.cash:
            raw_qty = int(self.cash / price / 100) * 100
            if raw_qty < 100:
                return {"ok": False, "error": f"现金不足 (可用 ¥{self.cash:.2f}，最低需 ¥{price*100:.2f})"}
            cost = raw_qty * price

        qty = raw_qty
        with self._lock:
            self.cash -= cost
            full_code = f"{market}{code}"
            if full_code in self.holdings:
                h = self.holdings[full_code]
                total_qty = h["qty"] + qty
                total_cost = h["total_cost"] + cost
                h["qty"] = total_qty
                h["avg_price"] = total_cost / total_qty
                h["total_cost"] = total_cost
            else:
                self.holdings[full_code] = {
                    "name": name, "qty": qty,
                    "avg_price": price, "total_cost": cost
                }
            trade = {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "action": "buy", "stock": name, "code": full_code,
                "qty": qty, "price": price, "amount": cost,
                "signal": signal, "source": source,
            }
            self.trades.append(trade)
        print(f"    💰 虚拟买入: {name} x{qty}股 @¥{price:.2f}  花费 ¥{cost:.2f}  [信号:{signal} 来源:{source}]", flush=True)
        return {"ok": True, "action": "buy", "qty": qty, "price": price,
                "amount": cost, "message": f"买入 {name} {qty}股 @¥{price:.2f}"}

    def _do_sell(self, ratio: float, code: str, market: str,
                 name: str, price: float, signal: str, source: str) -> dict:
        """卖出：卖出持仓的 ratio 比例"""
        full_code = f"{market}{code}"
        with self._lock:
            if full_code not in self.holdings or self.holdings[full_code]["qty"] <= 0:
                return {"ok": False, "error": f"未持有 {name}，无法卖出"}
            h = self.holdings[full_code]
            if ratio >= 1.0:
                qty = h["qty"]
            else:
                qty = int(h["qty"] * ratio / 100) * 100
                if qty < 100:
                    qty = min(100, h["qty"])
            if qty <= 0:
                return {"ok": False, "error": f"卖出数量为 0"}

            revenue = qty * price
            cost_basis = h["avg_price"] * qty
            self.cash += revenue
            h["qty"] -= qty
            h["total_cost"] -= cost_basis
            if h["qty"] <= 0:
                del self.holdings[full_code]
            trade = {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "action": "sell", "stock": name, "code": full_code,
                "qty": qty, "price": price, "amount": revenue,
                "signal": signal, "source": source,
                "pnl": round(revenue - cost_basis, 2),
            }
            self.trades.append(trade)
        print(f"    💰 虚拟卖出: {name} x{qty}股 @¥{price:.2f}  回收 ¥{revenue:.2f}  [信号:{signal} 来源:{source}]", flush=True)
        return {"ok": True, "action": "sell", "qty": qty, "price": price,
                "amount": revenue, "message": f"卖出 {name} {qty}股 @¥{price:.2f}"}

    def get_summary(self, price_map: dict[str, float] | None = None) -> dict:
        """获取账户摘要：现金、持仓、总资产、盈亏"""
        if price_map is None:
            price_map = {}
        with self._lock:
            holding_list = []
            market_value = 0.0
            total_cost_sum = 0.0
            for code, h in self.holdings.items():
                cur_price = price_map.get(code, h["avg_price"])
                mv = h["qty"] * cur_price
                pnl = mv - h["total_cost"]
                pnl_pct = (pnl / h["total_cost"] * 100) if h["total_cost"] > 0 else 0
                holding_list.append({
                    "code": code, "name": h["name"], "qty": h["qty"],
                    "avgPrice": round(h["avg_price"], 2),
                    "curPrice": round(cur_price, 2),
                    "marketValue": round(mv, 2),
                    "pnl": round(pnl, 2),
                    "pnlPct": round(pnl_pct, 2),
                })
                market_value += mv
                total_cost_sum += h["total_cost"]
            total_assets = self.cash + market_value
            total_pnl = total_assets - self.initial_cash
            total_pnl_pct = round(total_pnl / self.initial_cash * 100, 2)
            # 交易统计
            buy_trades = [t for t in self.trades if t["action"] == "buy"]
            sell_trades = [t for t in self.trades if t["action"] == "sell"]
            win_count = sum(1 for t in sell_trades if t.get("pnl", 0) > 0)
            lose_count = sum(1 for t in sell_trades if t.get("pnl", 0) < 0)
            return {
                "initialCash": self.initial_cash,
                "cash": round(self.cash, 2),
                "marketValue": round(market_value, 2),
                "totalAssets": round(total_assets, 2),
                "totalPnl": round(total_pnl, 2),
                "totalPnlPct": total_pnl_pct,
                "holdings": holding_list,
                "tradeCount": len(self.trades),
                "buyCount": len(buy_trades),
                "sellCount": len(sell_trades),
                "winCount": win_count,
                "loseCount": lose_count,
                "trades": self.trades[-20:],  # 最近 20 条
            }

    def reset(self):
        with self._lock:
            self.cash = self.initial_cash
            self.holdings.clear()
            self.trades.clear()


# 全局交易账户实例
account = TradingAccount(initial_cash=300000.0)


# ============ HTTP 处理器 ============
class ProxyHandler(http.server.SimpleHTTPRequestHandler):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT_DIR), **kwargs)

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {args[0]}", flush=True)

    def _send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    # ============ GET ============
    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            self.path = "/index.html"
        elif self.path.startswith("/api/stock-quote"):
            self._handle_stock_quote()
            return
        elif self.path == "/api/account":
            self._handle_account()
            return
        super().do_GET()

    def _handle_stock_quote(self):
        """GET /api/stock-quote?stock=中天科技  → 返回实时行情 JSON"""
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        stock_name = qs.get("stock", ["中天科技"])[0]

        market, code, display = resolve_stock(stock_name)
        realtime = fetch_stock_realtime(market, code)
        history = get_price_history(market, code)

        resp = {
            "stock": display,
            "code": code,
            "market": market,
            "realtime": realtime,
            "history": [{"time": time.strftime("%H:%M:%S", time.localtime(t)), "price": round(p, 2)} for t, p in history],
        }
        body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_cors()
        self.end_headers()
        self.wfile.write(body)

    def _handle_account(self):
        """GET /api/account → 返回账户摘要"""
        price_map = {}
        for code, _h in account.holdings.items():
            # code 格式为 "sh600522" 或 "600522"，兼容两种
            if code.startswith(("sh", "sz", "bj")):
                mkt, num = code[:2], code[2:]
            else:
                mkt, num = market_from_code(code), code
            rt = fetch_stock_realtime(mkt, num)
            if rt and not rt.get("suspended") and rt.get("price", 0) > 0:
                price_map[code] = rt["price"]
        resp = account.get_summary(price_map)
        body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_cors()
        self.end_headers()
        self.wfile.write(body)

    # ============ POST ============
    def do_POST(self):
        if self.path == "/api/chat":
            self._handle_chat()
        elif self.path == "/api/trade":
            self._handle_trade()
        elif self.path == "/api/account/reset":
            self._handle_account_reset()
        else:
            self.send_error(404, "Not Found")

    def _handle_chat(self):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            payload = json.loads(body)
        except (ValueError, json.JSONDecodeError):
            self._send_error_json(400, "请求体不是有效的 JSON")
            return

        stock_name = payload.get("stockName", "中天科技").strip()
        model_tier = payload.get("modelTier", DEFAULT_TIER)
        if model_tier not in MODEL_CONFIG:
            model_tier = DEFAULT_TIER
        ds_model = MODEL_CONFIG[model_tier]["deepseek"]
        gm_model = MODEL_CONFIG[model_tier]["gemini"]

        market, code, display = resolve_stock(stock_name)
        print(f"  📊 查询: {display} ({market}{code})  [模型: {model_tier}]", flush=True)

        # 1. 获取实时行情
        realtime = fetch_stock_realtime(market, code)
        if realtime and not realtime.get("suspended") and realtime.get("price", 0) > 0:
            print(f"    ✓ 实时价: ¥{realtime['price']:.2f}  {realtime['changePercent']:+.2f}%", flush=True)
            # 记录到历史
            add_price_record(market, code, realtime["price"])
        else:
            print(f"    ⚠ 未能获取实时行情", flush=True)

        # 2. 获取 10 分钟历史
        history = get_price_history(market, code)
        print(f"    ✓ 历史快照: {len(history)} 个", flush=True)

        # 2.5 搜索最新新闻
        news = search_stock_news(display)

        # 3. 构建 Prompt
        sys_prompt, user_prompt = build_prompt(display, market, code, realtime, history, news)

        # 4. 并行调用 DeepSeek + Gemini
        result_ds = [None]
        result_gm = [None]

        def call_deepseek():
            try:
                ai_body = json.dumps({
                    "model": ds_model,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    "temperature": 0.3,
                    "max_tokens": 4096,
                    "stream": False,
                }, ensure_ascii=False).encode("utf-8")

                req = urllib.request.Request(
                    DEEPSEEK_URL,
                    data=ai_body,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {API_KEY}",
                        "Accept": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=125) as resp:
                    ai_result = json.loads(resp.read().decode("utf-8"))
                    result_ds[0] = ai_result.get("choices", [{}])[0].get("message", {}).get("content", "")
                    print(f"    ← DeepSeek 响应: {len(result_ds[0])} 字符", flush=True)
            except Exception as e:
                result_ds[0] = f"[DeepSeek 错误] {e}"
                print(f"    ✗ DeepSeek 失败: {e}", flush=True)

        def call_gemini_thread():
            try:
                result_gm[0] = call_gemini(sys_prompt, user_prompt, gm_model)
                print(f"    ← Gemini 响应: {len(result_gm[0])} 字符", flush=True)
            except Exception as e:
                result_gm[0] = f"[Gemini 错误] {e}"
                print(f"    ✗ Gemini 失败: {e}", flush=True)

        print(f"    → 并行发送到 DeepSeek + Gemini...", flush=True)
        t1 = threading.Thread(target=call_deepseek)
        t2 = threading.Thread(target=call_gemini_thread)
        t1.start(); t2.start()
        t1.join(); t2.join()

        # 4.5 提取信号（仅用于前端展示，实际交易由前端驱动）
        ds_signal = extract_signal(result_ds[0] or "")
        gm_signal = extract_signal(result_gm[0] or "")
        print(f"    📡 信号提取: DeepSeek=[{ds_signal or '未识别'}]  Gemini=[{gm_signal or '未识别'}]", flush=True)

        # 5. 组装响应
        hist_json = [{"time": time.strftime("%H:%M:%S", time.localtime(t)), "price": round(p, 2)} for t, p in history]

        response = {
            "stockName": display,
            "stockCode": code,
            "market": market,
            "realtime": realtime,
            "history": hist_json,
            "aiResponse": result_ds[0],
            "geminiResponse": result_gm[0],
            "dsSignal": ds_signal,
            "gmSignal": gm_signal,
            "timestamp": int(time.time()),
        }

        resp_body = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_cors()
        self.end_headers()
        self.wfile.write(resp_body)

    def _send_error_json(self, code, message):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_cors()
        self.end_headers()
        err = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
        self.wfile.write(err)

    def _handle_trade(self):
        """POST /api/trade  →  {stockName, stockCode, market, price, signal, source}"""
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            payload = json.loads(body)
        except (ValueError, json.JSONDecodeError):
            self._send_error_json(400, "请求体不是有效的 JSON")
            return

        stock_name = payload.get("stockName", "").strip()
        stock_code = payload.get("stockCode", "").strip()
        market = payload.get("market", "").strip()
        if not market and stock_code:
            market = market_from_code(stock_code)
        price = float(payload.get("price", 0))
        signal = payload.get("signal", "").strip()
        source = payload.get("source", "unknown").strip()
        multiplier = float(payload.get("multiplier", 1.0))

        if not stock_name or not signal or price <= 0:
            self._send_error_json(400, "缺少必填字段: stockName, signal, price")
            return

        result = account.execute_signal(signal, stock_code, market, stock_name, price, source,
                                        ratio_multiplier=multiplier)
        if result.get("ok"):
            price_map = {}
            for code, _h in account.holdings.items():
                if code.startswith(("sh", "sz", "bj")):
                    mkt, num = code[:2], code[2:]
                else:
                    mkt, num = market_from_code(code), code
                rt = fetch_stock_realtime(mkt, num)
                if rt and not rt.get("suspended") and rt.get("price", 0) > 0:
                    price_map[code] = rt["price"]
            summary = account.get_summary(price_map)
            result["account"] = summary
        resp_body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_cors()
        self.end_headers()
        self.wfile.write(resp_body)

    def _handle_account_reset(self):
        """POST /api/account/reset → 重置账户"""
        account.reset()
        resp = {"ok": True, "message": "账户已重置", "initialCash": account.initial_cash}
        body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_cors()
        self.end_headers()
        self.wfile.write(body)


def main():
    print("=" * 56)
    print("   股票智能监控系统 — 本地代理服务器")
    print("=" * 56)
    print(f"   >> 监听地址: http://localhost:{PORT}")
    print(f"   >> 工作目录: {ROOT_DIR}")
    print(f"   >> 行情来源: 新浪财经 (hq.sinajs.cn)")
    print(f"   >> AI 快速: DeepSeek ({MODEL_CONFIG['fast']['deepseek']}) + Gemini ({MODEL_CONFIG['fast']['gemini']})")
    print(f"   >> AI 强力: DeepSeek ({MODEL_CONFIG['pro']['deepseek']}) + Gemini ({MODEL_CONFIG['pro']['gemini']})")
    print(f"   >> 支持多客户端并发访问 (ThreadingHTTPServer)")
    print(f"   >> 按 Ctrl+C 停止服务器")
    print("=" * 56)
    print()

    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), ProxyHandler)
    server.allow_reuse_address = True

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务器已停止。")
        server.server_close()
        sys.exit(0)


if __name__ == "__main__":
    main()
