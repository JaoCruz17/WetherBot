#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Weather Trading Bot v3 — Polymarket weather markets (live + paper)
====================================================================
Strategy logic with live CLOB order execution or isolated local paper trading.
Global weather markets: US cities in °F, international cities in °C.
NOTE: markets depend on Polymarket having a slug matching
"highest-temperature-in-<city>-on-<month>-<day>-<year>". Verify market availability.

Usage:
    python bot_v3.py --paper scan  # One simulated scan; no wallet required
    python bot_v3.py run --paper   # Continuous paper trading
    python bot_v3.py --paper status
    python bot_v3.py run           # Live trading (requires PK + WALLET)
    python bot_v3.py scan          # One live scan
    python bot_v3.py status        # Live balances + positions
    python bot_v3.py cancel        # Cancel all live open orders
"""

import re
import sys
import json
import math
import time
import os
import logging
import dotenv
import requests
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Callable, Any
from zoneinfo import ZoneInfo

# =============================================================================
# CONFIG
# =============================================================================

BOT_DIR = Path(__file__).parent
dotenv.load_dotenv(BOT_DIR / ".env")

with open(BOT_DIR / "config.json", encoding="utf-8") as f:
    _cfg = json.load(f)

# --- Wallet ---
PK        = os.getenv("PK", "")
WALLET    = os.getenv("WALLET", "")
SIG_TYPE  = int(os.getenv("SIG_TYPE", "0"))

# --- Trading ---
MAX_BET       = _cfg.get("max_bet", 2.0)
MIN_EV        = _cfg.get("min_ev", 0.10)
MAX_PRICE     = _cfg.get("max_price", 0.45)
MIN_VOLUME    = _cfg.get("min_volume", 500)
MIN_HOURS     = _cfg.get("min_hours", 2.0)
MAX_HOURS     = _cfg.get("max_hours", 72.0)
KELLY_FRAC    = _cfg.get("kelly_fraction", 0.25)
MAX_SLIPPAGE  = _cfg.get("max_slippage", 0.03)
SCAN_INTERVAL = _cfg.get("scan_interval", 3600)
VC_KEY        = _cfg.get("vc_key", "")

# --- CLOB ---
CLOB_HOST = "https://clob.polymarket.com"
CHAIN_ID  = 137   # Polygon

# --- Telegram ---
TELEGRAM_BOT_TOKEN = _cfg.get("telegram_bot_token", "")
TELEGRAM_CHAT_ID   = _cfg.get("telegram_chat_id", "")

# --- Paper trading (simulação, sem ordens reais) ---
def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}

PAPER = "--paper" in sys.argv[1:] or _env_flag("PAPER", False)
LIVE_DATA_DIR = BOT_DIR / "data"
PAPER_DATA_DIR = LIVE_DATA_DIR / "paper"
DATA_DIR = PAPER_DATA_DIR if PAPER else LIVE_DATA_DIR

# --- Contract addresses (Polygon) ---
USDC_ADDRESS            = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
CTF_EXCHANGE            = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
NEG_RISK_EXCHANGE       = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
ROUTER                  = "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"
CONDITIONAL_TOKENS      = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"

# --- Gas ---
MAX_FEE_PER_GAS = 200e9   # 200 gwei

# =============================================================================
# MATH
# =============================================================================

def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def bucket_prob(forecast, t_low, t_high, sigma=2.0):
    """
    Gaussian probability that the observed high resolves inside the bucket.
    Uses error function (math.erf) — no scipy needed.

    Markets resolve on whole degrees, so every edge is widened by 0.5:
    "20°C" covers 19.5-20.5 and "78-79°F" covers 77.5-79.5. Without this a
    single-degree bucket has zero width and the buckets of an event do not
    sum to 1.
    """
    f = float(forecast)
    if t_low == -999:
        return norm_cdf((t_high + 0.5 - f) / sigma)
    if t_high == 999:
        return 1.0 - norm_cdf((t_low - 0.5 - f) / sigma)
    z_low  = (t_low  - 0.5 - f) / sigma
    z_high = (t_high + 0.5 - f) / sigma
    return norm_cdf(z_high) - norm_cdf(z_low)

def calc_ev(p, price):
    if price <= 0 or price >= 1: return 0.0
    return round(p * (1.0 / price - 1.0) - (1.0 - p), 4)

def calc_kelly(p, price):
    if price <= 0 or price >= 1: return 0.0
    b = 1.0 / price - 1.0
    f = (p * b - (1.0 - p)) / b
    return round(min(max(0.0, f) * KELLY_FRAC, 1.0), 4)

MIN_BET = 1.0   # Polymarket rejects marketable BUY orders below $1

def bet_size(kelly, balance):
    """Bet size = Kelly fraction of the available balance, capped at MAX_BET."""
    raw = kelly * max(0.0, float(balance))
    return round(min(raw, MAX_BET), 2)

# =============================================================================
# COLORS
# =============================================================================

class C:
    GREEN  = "\033[92m"
    YELLOW = "\033[93m"
    RED    = "\033[91m"
    CYAN   = "\033[96m"
    GRAY   = "\033[90m"
    RESET  = "\033[0m"
    BOLD   = "\033[1m"

def ok(msg):   print(f"{C.GREEN}  ✅ {msg}{C.RESET}")
def warn(msg): print(f"{C.YELLOW}  ⚠️  {msg}{C.RESET}")
def info(msg): print(f"{C.CYAN}  {msg}{C.RESET}")
def skip(msg): print(f"{C.GRAY}  ⏸️  {msg}{C.RESET}")
def live(msg): print(f"{C.GREEN}  {msg}{C.RESET}")

# =============================================================================
# TIMEOUT WRAPPER — prevents CLOB/HTTP calls from hanging forever
# =============================================================================

def _timeout_call(func: Callable, args: tuple = (), kwargs: dict = None,
                  timeout: float = 10.0, default: Any = None) -> Any:
    """Run func in a thread with a timeout. Returns default on timeout."""
    kwargs = kwargs or {}
    result = [default]
    error = [None]

    def target():
        try:
            result[0] = func(*args, **kwargs)
        except Exception as e:
            error[0] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        return default
    if error[0]:
        raise error[0]
    return result[0]

# =============================================================================
# SELF-LEARNING SYSTEM — adapts strategy based on trade history
# =============================================================================

LEARNING_DIR = DATA_DIR / "learning"
LEARNING_DIR.mkdir(parents=True, exist_ok=True)
TRADE_LOG = LEARNING_DIR / "trade_log.json"
MODEL_FILE = LEARNING_DIR / "model.json"
LEARNING_WINDOW = 30  # Consider last N trades for adaptation

# Default model (conservative start)
_DEFAULT_MODEL = {
    "version": 1,
    "city_knowledge": {},      # city_slug -> {wins, losses, total_pnl, trades}
    "bucket_knowledge": {},   # bucket_range -> {wins, losses}
    "global": {"wins": 0, "losses": 0, "total_pnl": 0.0, "trades": 0},
    "kelly_adjustment": 1.0,  # multiplier on Kelly fraction
    "ev_floor": MIN_EV,       # adaptive EV threshold
    "max_kelly_frac": KELLY_FRAC,
    "confidence": 0.0,        # 0-1, how much to trust learned params
}

def _load_model() -> dict:
    if MODEL_FILE.exists():
        return json.loads(MODEL_FILE.read_text(encoding="utf-8"))
    # Deep copy nested learning dictionaries so modes never share mutations.
    return json.loads(json.dumps(_DEFAULT_MODEL))

def _save_model(model: dict):
    MODEL_FILE.write_text(json.dumps(model, indent=2, ensure_ascii=False), encoding="utf-8")

def record_trade(city_slug: str, bucket_low: float, bucket_high: float,
                outcome: str, pnl: float, cost: float, kelly: float, ev: float,
                market_id: str = ""):
    """
    Record a completed trade for self-learning.
    outcome: 'win' | 'loss' | 'pending'
    pnl: profit/loss amount in USDC
    """
    model = _load_model()

    # Load existing trade log
    log = []
    if TRADE_LOG.exists():
        log = json.loads(TRADE_LOG.read_text(encoding="utf-8"))

    # Append new trade
    trade = {
        "id": len(log) + 1,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "city": city_slug,
        "bucket": f"{bucket_low}-{bucket_high}",
        "outcome": outcome,
        "pnl": round(pnl, 4),
        "cost": round(cost, 4),
        "kelly": round(kelly, 4),
        "ev": round(ev, 4),
    }
    if market_id:
        trade["market_id"] = str(market_id)
    log.append(trade)

    # Keep only recent trades
    log = log[-LEARNING_WINDOW:]
    TRADE_LOG.write_text(json.dumps(log, indent=2, ensure_ascii=False), encoding="utf-8")

    # Update model based on resolved trades only
    resolved = [t for t in log if t["outcome"] in ("win", "loss")]
    if not resolved:
        _save_model(model)
        return

    wins = sum(1 for t in resolved if t["outcome"] == "win")
    losses = sum(1 for t in resolved if t["outcome"] == "loss")
    total_pnl = sum(t["pnl"] for t in resolved)
    total_trades = len(resolved)
    winrate = wins / total_trades if total_trades > 0 else 0.5

    avg_win = sum(t["pnl"] for t in resolved if t["outcome"] == "win") / wins if wins > 0 else 1.0
    avg_loss = abs(sum(t["pnl"] for t in resolved if t["outcome"] == "loss") / losses) if losses > 0 else 1.0

    # Global update
    model["global"] = {
        "wins": wins, "losses": losses,
        "total_pnl": round(total_pnl, 4),
        "trades": total_trades,
    }

    # City-level knowledge
    for city in set(t["city"] for t in resolved):
        city_trades = [t for t in resolved if t["city"] == city]
        city_wins = sum(1 for t in city_trades if t["outcome"] == "win")
        city_losses = sum(1 for t in city_trades if t["outcome"] == "loss")
        city_pnl = sum(t["pnl"] for t in city_trades)
        model["city_knowledge"][city] = {
            "wins": city_wins, "losses": city_losses,
            "total_pnl": round(city_pnl, 4),
            "trades": len(city_trades),
        }

    # Bucket-level knowledge
    for bucket in set(t["bucket"] for t in resolved):
        b_trades = [t for t in resolved if t["bucket"] == bucket]
        b_wins = sum(1 for t in b_trades if t["outcome"] == "win")
        b_losses = sum(1 for t in b_trades if t["outcome"] == "loss")
        model["bucket_knowledge"][bucket] = {
            "wins": b_wins, "losses": b_losses,
        }

    # Adaptive Kelly: lower if winrate < 50% or poor PnL
    if total_trades >= 5:
        if winrate < 0.45 or total_pnl < -1.0:
            model["kelly_adjustment"] = max(0.25, model["kelly_adjustment"] * 0.8)
            model["ev_floor"] = min(0.20, model["ev_floor"] * 1.1)
        elif winrate > 0.55 and total_pnl > 2.0:
            model["kelly_adjustment"] = min(1.0, model["kelly_adjustment"] * 1.1)
            model["ev_floor"] = max(MIN_EV, model["ev_floor"] * 0.95)

        model["max_kelly_frac"] = round(KELLY_FRAC * model["kelly_adjustment"], 4)
        model["confidence"] = min(1.0, total_trades / 20.0)

    _save_model(model)

def get_adjusted_kelly(base_kelly: float) -> float:
    """Apply learned adjustment to Kelly fraction."""
    model = _load_model()
    adj = model.get("kelly_adjustment", 1.0)
    capped = min(base_kelly * adj, model.get("max_kelly_frac", KELLY_FRAC))
    return round(capped, 4)

def get_adjusted_ev_floor() -> float:
    """Get adaptive EV threshold based on recent performance."""
    model = _load_model()
    return model.get("ev_floor", MIN_EV)

def get_city_winrate(city_slug: str) -> float:
    """Get learned winrate for a specific city (0.5 if unknown)."""
    model = _load_model()
    city = model.get("city_knowledge", {}).get(city_slug)
    if not city or city["trades"] < 2:
        return 0.5
    total = city["wins"] + city["losses"]
    return city["wins"] / total

def get_learning_stats() -> dict:
    """Return current learning model summary."""
    model = _load_model()
    g = model.get("global", {})
    trades = g.get("trades", 0)
    if trades == 0:
        return {"trades": 0, "winrate": "N/A", "pnl": "$0.00", "confidence": "0%",
                "kelly_adj": "1.0x", "ev_floor": f"{MIN_EV*100:.0f}%"}
    wr = g.get("wins", 0) / trades
    return {
        "trades": trades,
        "winrate": f"{wr:.0%}",
        "pnl": f"${g.get('total_pnl', 0):.2f}",
        "confidence": f"{model.get('confidence', 0)*100:.0f}%",
        "kelly_adj": f"{model.get('kelly_adjustment', 1.0):.2f}x",
        "ev_floor": f"{model.get('ev_floor', MIN_EV)*100:.0f}%",
    }

# =============================================================================
# CLOB CLIENT
# =============================================================================

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, MarketOrderArgs, OrderType

_clob: ClobClient = None

def get_clob() -> ClobClient:
    global _clob
    if PAPER:
        raise RuntimeError("CLOB access is disabled in paper mode")
    if _clob is None:
        _clob = ClobClient(
            host=CLOB_HOST,
            chain_id=CHAIN_ID,
            key=PK,
        )
    return _clob

# =============================================================================
# ON-CHAIN HELPERS
# =============================================================================

from web3 import Web3
from eth_account import Account

_w3: Web3 = None

def get_w3() -> Web3:
    global _w3
    if PAPER:
        raise RuntimeError("Blockchain access is disabled in paper mode")
    if _w3 is None:
        _w3 = Web3(Web3.HTTPProvider("https://1rpc.io/matic"))
    return _w3

def get_nonce(wallet: str) -> int:
    return get_w3().eth.get_transaction_count(wallet)

def send_tx(w3, signed_txn):
    return w3.eth.send_raw_transaction(signed_txn).hex()

def wait_for_receipt(w3, tx_hash: str, timeout=120):
    start = time.time()
    while time.time() - start < timeout:
        try:
            receipt = w3.eth.get_transaction_receipt(tx_hash)
            if receipt and receipt["status"] == 1:
                return receipt
        except Exception:
            pass
        time.sleep(2)
    return None

# =============================================================================
# BALANCE CHECK
# =============================================================================
def get_usdc_balance(wallet: str) -> float:
    """Get USDC.e balance on Polygon via raw eth_call (avoids web3 contract ABI issues)."""
    if PAPER:
        raise RuntimeError("Wallet balance is unavailable in paper mode")
    w3 = get_w3()
    wallet_checksum = Web3.to_checksum_address(wallet)
    usdc_checksum = Web3.to_checksum_address(USDC_ADDRESS)

    #balanceOf(address) — the "data" is the function selector hash + padded address
    selector = "0x70a08231"  # balanceOf(address)
    data = selector + wallet_checksum[2:].lower().rjust(64, '0')

    try:
        result = w3.eth.call({
            "to": usdc_checksum,
            "data": data,
        })
        bal = int.from_bytes(result, "big")
        return bal / 1e6  # USDC.e = 6 decimals
    except Exception as e:
        warn(f"Balance check failed: {e}")
        return 0.0

def get_pol_balance(wallet: str) -> float:
    if PAPER:
        raise RuntimeError("Wallet balance is unavailable in paper mode")
    w3 = get_w3()
    bal = w3.eth.get_balance(Web3.to_checksum_address(wallet))
    return int(bal) / 1e18

# =============================================================================
# TELEGRAM NOTIFICATIONS
# =============================================================================

_tg_session = requests.Session()

def send_telegram(text: str, retry=2) -> bool:
    """Send a message via Telegram Bot API. Returns True on success."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for attempt in range(retry + 1):
        try:
            r = _tg_session.post(url, json=payload, timeout=(5, 10))
            if r.status_code == 200:
                return True
        except Exception:
            pass
        if attempt < retry:
            time.sleep(1)
    return False

def tg_signal(city: str, horizon: str, date: str, bucket_label: str,
              forecast_temp: float, entry_price: float, cost: float,
              ev: float, kelly: float, success: bool, reason: str = "",
              paper: bool = False, unit: str = "F"):
    """Send a trade signal notification to Telegram."""
    tag = "📄 PAPER" if paper else "💰 LIVE"
    if success:
        msg = (
            f"📍 <b>{city} {horizon}</b> — {date}\n"
            f"🌡 Forecast: <b>{forecast_temp}°{unit}</b>\n"
            f"🎯 Bucket: <b>{bucket_label}</b>\n"
            f"💰 Cost: <b>${cost:.2f}</b> @ <b>${entry_price:.3f}</b>\n"
            f"📈 EV: <b>+{ev:.2f}</b> | Kelly: <b>{kelly:.2f}</b>\n"
            f"{tag} <b>ORDER FILLED</b>"
        )
    else:
        msg = (
            f"📍 <b>{city} {horizon}</b> — {date}\n"
            f"🌡 Forecast: <b>{forecast_temp}°{unit}</b>\n"
            f"🎯 Bucket: <b>{bucket_label}</b>\n"
            f"{tag} <b>ORDER FAILED:</b> {reason}"
        )
    send_telegram(msg)

def tg_scan_summary(new_trades: int, errors: int, balance: float, cities: int,
                     top_signals: list = None, open_positions: list = None,
                     paper: bool = False):
    """Send a detailed scan summary to Telegram."""
    status_emoji = "✅" if errors == 0 else "⚠️"
    mode_tag = "📄 PAPER" if paper else "💰 LIVE"
    balance_label = "Virtual cash" if paper else "USDC.e balance"
    lines = [
        f"🔔 <b>{mode_tag} — Weather Bot Scan Report</b>",
        f"{status_emoji} Cities: {cities} | New trades: {new_trades} | Errors: {errors}",
        f"💰 {balance_label}: <b>${balance:.4f}</b>",
    ]

    if open_positions:
        lines.append("")
        lines.append(f"📊 <b>Open Positions ({len(open_positions)}):</b>")
        for market in open_positions[:5]:
            pos = market.get("position", market)
            low = pos.get("bucket_low", "?")
            high = pos.get("bucket_high", "?")
            unit = pos.get("unit", market.get("unit", "F"))
            pnl = pos.get("pnl")
            pnl_str = "pending" if pnl is None else f"${float(pnl):+.2f}"
            entry = float(pos.get("entry_price", 0) or 0)
            cost = float(pos.get("cost", 0) or 0)
            city = market.get("city_name", market.get("city", "Market"))
            date = market.get("date", "")
            lines.append(
                f"  • {city} {date} | {low}-{high}°{unit} | "
                f"entry ${entry:.3f} | cost ${cost:.2f} | PnL {pnl_str}"
            )
        if len(open_positions) > 5:
            lines.append(f"  ...and {len(open_positions) - 5} more")
    else:
        lines.extend(["", "📊 <b>Open Positions:</b> 0"])

    if top_signals:
        lines.append("")
        lines.append(f"🎯 <b>Top EV Signals ({len(top_signals)} found):</b>")
        for sig in top_signals[:5]:
            lines.append(
                f"  • {sig['city']} {sig['horizon']} | "
                f"{sig['bucket']} | EV <b>+{sig['ev']:.2f}</b> | "
                f"${sig['price']:.3f} (market) vs ${sig['true_prob']:.3f} (model)"
            )

    send_telegram("\n".join(lines))

# =============================================================================
# APPROVAL CHECK
# =============================================================================

def is_approved(token: str, spender: str, wallet: str) -> bool:
    """Check if spender is approved for token (USDC.e)."""
    if PAPER:
        return False
    w3 = get_w3()
    usdc_abi = [
        {
            "name": "allowance",
            "inputs": [
                {"name": "owner", "type": "address"},
                {"name": "spender", "type": "address"}
            ],
            "outputs": [{"name": "", "type": "uint256"}],
            "stateMutability": "view",
            "type": "function"
        }
    ]
    usdc = w3.eth.contract(
        address=Web3.to_checksum_address(token),
        abi=usdc_abi
    )
    try:
        allowance = usdc.functions.allowance(
            Web3.to_checksum_address(wallet),
            Web3.to_checksum_address(spender)
        ).call()
        return allowance > 0
    except Exception:
        return False

def approve_token(token: str, spender: str, wallet: str, private_key: str,
                  amount_wei: int = 2**256 - 1, max_fee: int = MAX_FEE_PER_GAS):
    """Approve spender to spend token on behalf of wallet."""
    if PAPER:
        warn("Paper mode: on-chain approvals are disabled.")
        return False
    w3 = get_w3()
    usdc_abi = [
        {
            "name": "approve",
            "inputs": [
                {"name": "spender", "type": "address"},
                {"name": "amount", "type": "uint256"}
            ],
            "outputs": [{"name": "", "type": "bool"}],
            "stateMutability": "nonpayable",
            "type": "function"
        }
    ]
    usdc = w3.eth.contract(
        address=Web3.to_checksum_address(token),
        abi=usdc_abi
    )
    nonce = get_nonce(wallet)
    build = usdc.functions.approve(
        Web3.to_checksum_address(spender),
        amount_wei
    ).build_transaction({
        "from": wallet,
        "nonce": nonce,
        "maxFeePerGas": max_fee,
        "maxPriorityFeePerGas": 25e9,
        "chainId": CHAIN_ID,
    })
    signed = w3.eth.account.sign_transaction(build, private_key)
    tx_hash = send_tx(w3, signed.raw_transaction)
    live(f"Approve tx: {tx_hash}")
    receipt = wait_for_receipt(w3, tx_hash)
    if receipt:
        ok(f"Approved {spender} for {token[:10]}...")
        return True
    warn(f"Approval tx failed: {tx_hash}")
    return False

def ensure_approvals():
    """Ensure all required approvals are set before trading."""
    if PAPER:
        ok("Paper mode: on-chain approvals skipped")
        return
    wallet = WALLET
    required = [
        (USDC_ADDRESS, CTF_EXCHANGE),
        (USDC_ADDRESS, NEG_RISK_EXCHANGE),
        (USDC_ADDRESS, ROUTER),
    ]
    for token, spender in required:
        if not is_approved(token, spender, wallet):
            warn(f"Missing approval: {spender[:10]} for {token[:10]}")
            ok(f"Approving {spender[:10]}...")
            approve_token(token, spender, wallet, PK)
            time.sleep(5)  # Wait for confirmation
        else:
            ok(f"Already approved: {spender[:10]}")

# =============================================================================
# ORDER EXECUTION
# =============================================================================

def place_buy_order(market_id: str, token_id: str, price: float, shares: float,
                   private_key: str, wallet: str) -> dict:
    """
    Place a BUY order on Polymarket CLOB.
    Uses FOK (Fill-Or-Kill) market order to guarantee execution.
    Returns dict with success status and details.
    Uses _timeout_call to prevent indefinite hangs.
    Balance check is done on-chain — we always attempt the order for consistency.
    """
    if PAPER:
        return {"success": False, "reason": "Live order placement is disabled in paper mode"}
    cost = round(shares * price, 4)

    if not is_approved(USDC_ADDRESS, ROUTER, wallet):
        return {"success": False, "reason": "Router approval missing"}

    # --- Market order via CLOB (with 10s timeout) ---
    order_args = MarketOrderArgs(
        token_id=token_id,
        amount=cost,   # For BUY: amount is in dollars (USDC)
        side="BUY",
        price=price,
    )

    try:
        clob = get_clob()
        # assert_level_1_auth first (fast, with timeout)
        auth_ok = _timeout_call(clob.assert_level_1_auth, timeout=10.0)
        if auth_ok is None:
            return {"success": False, "reason": "CLOB auth timeout (>10s)"}

        # create_market_order (network call, with 10s timeout)
        order_result = _timeout_call(
            clob.create_market_order, args=(order_args,), timeout=10.0
        )
        if order_result is None:
            return {"success": False, "reason": "Order execution timeout (>10s)"}

        live(f"Market order placed: {order_result}")

    except Exception as e:
        return {"success": False, "reason": f"Order failed: {e}"}

    return {
        "success": True,
        "market_id": market_id,
        "token_id": token_id,
        "price": price,
        "shares": shares,
        "cost": cost,
        "order_id": order_result.get("orderID") if isinstance(order_result, dict) else str(order_result),
    }

def cancel_order(order_id: str) -> bool:
    """Cancel a specific order by ID."""
    if PAPER:
        warn("Paper mode: cancelling live orders is disabled.")
        return False
    clob = get_clob()
    try:
        clob.cancel(order_id)
        ok(f"Cancelled order: {order_id[:20]}...")
        return True
    except Exception as e:
        warn(f"Cancel failed: {e}")
        return False

def cancel_all_orders() -> int:
    """Cancel all open orders. Returns count of cancelled orders."""
    if PAPER:
        warn("Paper mode: cancelling live orders is disabled.")
        return 0
    clob = get_clob()
    try:
        result = clob.cancel_all()
        count = result.get("count", 0) if isinstance(result, dict) else 0
        ok(f"Cancelled {count} orders")
        return count
    except Exception as e:
        warn(f"Cancel all failed: {e}")
        return 0

# =============================================================================
# LOCATIONS & WEATHER DATA
# =============================================================================

LOCATIONS = {
    # --- Americas (US = °F, others = °C) ---
    "nyc":          {"lat": 40.7772,  "lon": -73.8726, "name": "New York City", "station": "KLGA", "unit": "F", "region": "americas"},
    "chicago":      {"lat": 41.9742,  "lon": -87.9073, "name": "Chicago",       "station": "KORD", "unit": "F", "region": "americas"},
    "miami":        {"lat": 25.7959,  "lon": -80.2870, "name": "Miami",         "station": "KMIA", "unit": "F", "region": "americas"},
    "dallas":       {"lat": 32.8471,  "lon": -96.8518, "name": "Dallas",        "station": "KDAL", "unit": "F", "region": "americas"},
    "seattle":      {"lat": 47.4502,  "lon": -122.3088,"name": "Seattle",       "station": "KSEA", "unit": "F", "region": "americas"},
    "atlanta":      {"lat": 33.6407,  "lon": -84.4277, "name": "Atlanta",       "station": "KATL", "unit": "F", "region": "americas"},
    "losangeles":   {"lat": 33.9382, "lon": -118.3866, "name": "Los Angeles",   "station": "KLAX", "unit": "F", "region": "americas", "slug": "los-angeles"},
    "sanfrancisco": {"lat": 37.6196, "lon": -122.3656, "name": "San Francisco", "station": "KSFO", "unit": "F", "region": "americas", "slug": "san-francisco"},
    "denver":       {"lat": 39.8466, "lon": -104.6562, "name": "Denver",        "station": "KDEN", "unit": "F", "region": "americas"},
    "austin":       {"lat": 30.1831, "lon": -97.6806, "name": "Austin",        "station": "KAUS", "unit": "F", "region": "americas"},
    "houston":      {"lat": 29.6458, "lon": -95.2821, "name": "Houston",       "station": "KHOU", "unit": "F", "region": "americas"},
    "toronto":      {"lat": 43.6777,  "lon": -79.6248, "name": "Toronto",       "station": "CYYZ", "unit": "C", "region": "americas"},
    "mexicocity":   {"lat": 19.4361, "lon": -99.0719, "name": "Mexico City",   "station": "MMMX", "unit": "C", "region": "americas", "slug": "mexico-city"},
    "buenosaires":  {"lat": -34.8222, "lon": -58.5358, "name": "Buenos Aires", "station": "SAEZ", "unit": "C", "region": "americas", "slug": "buenos-aires"},
    "saopaulo":     {"lat": -23.4356, "lon": -46.4731, "name": "Sao Paulo",     "station": "SBGR", "unit": "C", "region": "americas", "slug": "sao-paulo"},
    "panamacity":   {"lat": 8.9670, "lon": -79.5550, "name": "Panama City",   "station": "MPMG", "unit": "C", "region": "americas", "slug": "panama-city"},
    # --- Europe / Middle East / Africa (°C) ---
    "ankara":       {"lat": 40.1280, "lon": 32.9950, "name": "Ankara",       "station": "LTAC", "unit": "C", "region": "europe"},
    "istanbul":     {"lat": 41.2800,  "lon": 28.7400,  "name": "Istanbul",     "station": "LTFM", "unit": "C", "region": "europe"},
    "moscow":       {"lat": 55.5920, "lon": 37.2610, "name": "Moscow",       "station": "UUWW", "unit": "C", "region": "europe"},
    "london":       {"lat": 51.5050, "lon": 0.0550, "name": "London",       "station": "EGLC", "unit": "C", "region": "europe"},
    "paris":        {"lat": 48.9670, "lon": 2.4280, "name": "Paris",        "station": "LFPB", "unit": "C", "region": "europe"},
    "munich":       {"lat": 48.3500,  "lon": 11.7900,  "name": "Munich",       "station": "EDDM", "unit": "C", "region": "europe"},
    "milan":        {"lat": 45.6310, "lon": 8.7280, "name": "Milan",        "station": "LIMC", "unit": "C", "region": "europe"},
    "warsaw":       {"lat": 52.1700,  "lon": 20.9700,  "name": "Warsaw",       "station": "EPWA", "unit": "C", "region": "europe"},
    "madrid":       {"lat": 40.4700,  "lon": -3.5600,  "name": "Madrid",       "station": "LEMD", "unit": "C", "region": "europe"},
    "telaviv":      {"lat": 32.0110, "lon": 34.8870, "name": "Tel Aviv",     "station": "LLBG", "unit": "C", "region": "mea", "slug": "tel-aviv"},
    "amsterdam":    {"lat": 52.3100,  "lon": 4.7600,   "name": "Amsterdam",    "station": "EHAM", "unit": "C", "region": "europe"},
    "helsinki":     {"lat": 60.3200,  "lon": 24.9700,  "name": "Helsinki",     "station": "EFHK", "unit": "C", "region": "europe"},
    "capetown":     {"lat": -33.9700, "lon": 18.6000, "name": "Cape Town",    "station": "FACT", "unit": "C", "region": "africa", "slug": "cape-town"},
    "jeddah":       {"lat": 21.6850, "lon": 39.1660, "name": "Jeddah",       "station": "OEJN", "unit": "C", "region": "mea"},
    # --- APAC (°C) --- Hong Kong resolves on the HK Observatory, not an airport METAR: no station.
    "seoul":        {"lat": 37.4690, "lon": 126.4510, "name": "Seoul",        "station": "RKSI", "unit": "C", "region": "apac"},
    "busan":        {"lat": 35.1790, "lon": 128.9380, "name": "Busan",        "station": "RKPK", "unit": "C", "region": "apac"},
    "hongkong":     {"lat": 22.3019, "lon": 114.1742, "name": "Hong Kong",    "station": "", "unit": "C", "region": "apac", "slug": "hong-kong"},
    "taipei":       {"lat": 25.0690, "lon": 121.5520, "name": "Taipei",       "station": "RCSS", "unit": "C", "region": "apac"},
    "shanghai":     {"lat": 31.1400,  "lon": 121.8100, "name": "Shanghai",     "station": "ZSPD", "unit": "C", "region": "apac"},
    "beijing":      {"lat": 40.0800,  "lon": 116.5800, "name": "Beijing",      "station": "ZBAA", "unit": "C", "region": "apac"},
    "qingdao":      {"lat": 36.3620, "lon": 120.0870, "name": "Qingdao",      "station": "ZSQD", "unit": "C", "region": "apac"},
    "wuhan":        {"lat": 30.7830, "lon": 114.2050, "name": "Wuhan",        "station": "ZHHH", "unit": "C", "region": "apac"},
    "chengdu":      {"lat": 30.5800,  "lon": 103.9500, "name": "Chengdu",      "station": "ZUUU", "unit": "C", "region": "apac"},
    "chongqing":    {"lat": 29.7200,  "lon": 106.6400, "name": "Chongqing",    "station": "ZUCK", "unit": "C", "region": "apac"},
    "shenzhen":     {"lat": 22.6390, "lon": 113.8030, "name": "Shenzhen",     "station": "ZGSZ", "unit": "C", "region": "apac"},
    "guangzhou":    {"lat": 23.3900,  "lon": 113.3000, "name": "Guangzhou",    "station": "ZGGG", "unit": "C", "region": "apac"},
    "jinan":        {"lat": 36.6500,  "lon": 117.1200, "name": "Jinan",        "station": "ZSJN", "unit": "C", "region": "apac"},
    "zhengzhou":    {"lat": 34.7500,  "lon": 113.6200, "name": "Zhengzhou",    "station": "ZHCC", "unit": "C", "region": "apac"},
    "singapore":    {"lat": 1.3600,   "lon": 103.9900, "name": "Singapore",    "station": "WSSS", "unit": "C", "region": "apac"},
    "tokyo":        {"lat": 35.5500,  "lon": 139.7800, "name": "Tokyo",        "station": "RJTT", "unit": "C", "region": "apac"},
    "kualalumpur":  {"lat": 2.7470, "lon": 101.7140, "name": "Kuala Lumpur", "station": "WMKK", "unit": "C", "region": "apac", "slug": "kuala-lumpur"},
    "manila":       {"lat": 14.5100,  "lon": 121.0200, "name": "Manila",       "station": "RPLL", "unit": "C", "region": "apac"},
    "wellington":   {"lat": -41.3300, "lon": 174.8100, "name": "Wellington",   "station": "NZWN", "unit": "C", "region": "apac"},
    # --- South Asia (°C) ---
    "lucknow":      {"lat": 26.7600,  "lon": 80.8900,  "name": "Lucknow",      "station": "VILK", "unit": "C", "region": "south_asia"},
    "karachi":      {"lat": 24.9100,  "lon": 67.1000,  "name": "Karachi",      "station": "OPKC", "unit": "C", "region": "south_asia"},
}

TIMEZONES = {
    # Americas
    "nyc": "America/New_York", "chicago": "America/Chicago", "miami": "America/New_York",
    "dallas": "America/Chicago", "seattle": "America/Los_Angeles", "atlanta": "America/New_York",
    "losangeles": "America/Los_Angeles", "sanfrancisco": "America/Los_Angeles",
    "denver": "America/Denver", "austin": "America/Chicago", "houston": "America/Chicago",
    "toronto": "America/Toronto", "mexicocity": "America/Mexico_City",
    "buenosaires": "America/Argentina/Buenos_Aires", "saopaulo": "America/Sao_Paulo",
    "panamacity": "America/Panama",
    # Europe / MEA
    "ankara": "Europe/Istanbul", "istanbul": "Europe/Istanbul", "moscow": "Europe/Moscow",
    "london": "Europe/London", "paris": "Europe/Paris", "munich": "Europe/Berlin",
    "milan": "Europe/Rome", "warsaw": "Europe/Warsaw", "madrid": "Europe/Madrid",
    "telaviv": "Asia/Jerusalem", "amsterdam": "Europe/Amsterdam", "helsinki": "Europe/Helsinki",
    "capetown": "Africa/Johannesburg", "jeddah": "Asia/Riyadh",
    # APAC
    "seoul": "Asia/Seoul", "busan": "Asia/Seoul", "hongkong": "Asia/Hong_Kong",
    "taipei": "Asia/Taipei", "shanghai": "Asia/Shanghai", "beijing": "Asia/Shanghai",
    "qingdao": "Asia/Shanghai", "wuhan": "Asia/Shanghai", "chengdu": "Asia/Shanghai",
    "chongqing": "Asia/Shanghai", "shenzhen": "Asia/Shanghai", "guangzhou": "Asia/Shanghai",
    "jinan": "Asia/Shanghai", "zhengzhou": "Asia/Shanghai", "singapore": "Asia/Singapore",
    "tokyo": "Asia/Tokyo", "kualalumpur": "Asia/Kuala_Lumpur", "manila": "Asia/Manila",
    "wellington": "Pacific/Auckland",
    # South Asia
    "lucknow": "Asia/Kolkata", "karachi": "Asia/Karachi",
}

MONTHS = ["january","february","march","april","may","june",
          "july","august","september","october","november","december"]


def get_ecmwf(city_slug, dates):
    """ECMWF via Open-Meteo. Returns dict {date: temp} in the city's unit."""
    loc = LOCATIONS[city_slug]
    tunit = "fahrenheit" if loc.get("unit", "F") == "F" else "celsius"
    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={loc['lat']}&longitude={loc['lon']}"
        f"&daily=temperature_2m_max&temperature_unit={tunit}"
        f"&forecast_days=7&timezone={TIMEZONES.get(city_slug, 'UTC')}"
        f"&models=ecmwf_ifs025&bias_correction=true"
    )
    result = {}
    for attempt in range(3):
        try:
            data = requests.get(url, timeout=(5, 10)).json()
            if "error" not in data:
                for date, temp in zip(data["daily"]["time"], data["daily"]["temperature_2m_max"]):
                    if date in dates and temp is not None:
                        result[date] = round(float(temp), 1)
            break
        except Exception as e:
            if attempt < 2:
                time.sleep(2)
            else:
                warn(f"ECMWF error for {city_slug}: {e}")
    return result

def city_tz(city_slug):
    try:
        return ZoneInfo(TIMEZONES.get(city_slug, "UTC"))
    except Exception:
        return timezone.utc

def city_dates(city_slug, days=4):
    """Market dates are local calendar days, so count from the city's own today."""
    local_now = datetime.now(city_tz(city_slug))
    return [(local_now + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]

def get_metar(city_slug, date):
    """
    Highest temperature observed so far on the local day `date`, in the city's unit.
    Routine METARs only — SPECI reports do not count for market resolution.
    """
    loc = LOCATIONS[city_slug]
    if not loc.get("station"):
        return None
    tz = city_tz(city_slug)
    try:
        url = f"https://aviationweather.gov/api/data/metar?ids={loc['station']}&format=json&hours=30"
        data = requests.get(url, timeout=(5, 8)).json()
        temps = []
        for obs in data if isinstance(data, list) else []:
            temp_c = obs.get("temp")
            obs_time = obs.get("obsTime")
            if temp_c is None or obs_time is None or obs.get("metarType") == "SPECI":
                continue
            local_day = datetime.fromtimestamp(float(obs_time), tz).strftime("%Y-%m-%d")
            if local_day == date:
                temps.append(float(temp_c))
        if temps:
            t = max(temps)
            if loc.get("unit", "F") == "F":
                t = t * 9/5 + 32
            return round(t, 1)
    except Exception as e:
        warn(f"METAR error for {city_slug}: {e}")
    return None

def get_forecast_snapshot(city_slug, dates):
    """Get best temperature forecast for each date. Returns {date: {temp, source}}."""
    ecmwf = get_ecmwf(city_slug, dates)
    today = datetime.now(city_tz(city_slug)).strftime("%Y-%m-%d")
    result = {}
    for date in dates:
        best = ecmwf.get(date)
        best_source = "ecmwf"
        # The day's high can't end below what the station already reported today,
        # so METAR only ever raises the forecast (the current reading is not the high).
        if date == today and best is not None:
            metar = get_metar(city_slug, date)
            if metar is not None and metar > best:
                best = metar
                best_source = "metar"
        if best is not None:
            result[date] = {"temp": best, "source": best_source}
    return result

# =============================================================================
# POLYMARKET
# =============================================================================

def get_polymarket_event(city_slug, month, day, year):
    market_slug = LOCATIONS.get(city_slug, {}).get("slug", city_slug)
    slug = f"highest-temperature-in-{market_slug}-on-{month}-{day}-{year}"
    try:
        r = requests.get(f"https://gamma-api.polymarket.com/events?slug={slug}", timeout=(5, 8))
        data = r.json()
        if data and isinstance(data, list) and len(data) > 0:
            return data[0]
    except Exception as e:
        warn(f"Polymarket API error: {e}")
    return None

def get_market_price(market_id):
    try:
        r = requests.get(f"https://gamma-api.polymarket.com/markets/{market_id}", timeout=(3, 5))
        data = r.json()
        prices = json.loads(data.get("outcomePrices", "[0.5,0.5]"))
        return float(prices[0]), float(prices[1]) if len(prices) > 1 else float(prices[0])
    except Exception:
        return None, None

def parse_temp_range(question):
    if not question: return None
    num = r'(-?\d+(?:\.\d+)?)'
    if re.search(r'or below', question, re.IGNORECASE):
        m = re.search(num + r'[°]?[FC] or below', question, re.IGNORECASE)
        if m: return (-999.0, float(m.group(1)))
    if re.search(r'or higher', question, re.IGNORECASE):
        m = re.search(num + r'[°]?[FC] or higher', question, re.IGNORECASE)
        if m: return (float(m.group(1)), 999.0)
    m = re.search(r'between ' + num + r'-' + num + r'[°]?[FC]', question, re.IGNORECASE)
    if m: return (float(m.group(1)), float(m.group(2)))
    m = re.search(r'be ' + num + r'[°]?[FC] on', question, re.IGNORECASE)
    if m:
        v = float(m.group(1))
        return (v, v)
    return None


def market_unit(question):
    """Detect the temperature unit (C/F) used in a Polymarket question."""
    if not question:
        return None
    # Only a unit attached to a number counts ("59°F", "-2°C"); a bare " c"
    # would also match "New York City" or "Chicago".
    m = re.search(r'\d\s*°?\s*([CF])\b', question, re.IGNORECASE)
    return m.group(1).upper() if m else None


def to_unit(temp, from_unit, to_unit):
    """Convert a temperature between Fahrenheit and Celsius."""
    if from_unit == to_unit:
        return temp
    if from_unit == "F" and to_unit == "C":
        return (temp - 32) * 5 / 9
    return temp * 9 / 5 + 32


def hours_to_resolution(end_date_str):
    try:
        end = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
        return max(0.0, (end - datetime.now(timezone.utc)).total_seconds() / 3600)
    except Exception:
        return 999.0

def in_bucket(forecast, t_low, t_high):
    # Same half-degree edges as bucket_prob, so 79.6 lands in 80-81 instead of in no bucket.
    return t_low - 0.5 <= float(forecast) < t_high + 0.5

# =============================================================================
# STATE (local JSON)
# =============================================================================

DATA_DIR = PAPER_DATA_DIR if PAPER else LIVE_DATA_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)
MARKETS_DIR = DATA_DIR / "markets"
MARKETS_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / ("state.json" if PAPER else "state_v3.json")

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {
        "balance": 0.0,
        "starting_balance": 0.0,
        "total_trades": 0,
        "wins": 0,
        "losses": 0,
        "open_orders": {},
    }

def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

# --- Paper trading state ---
PAPER_STATE_FILE = PAPER_DATA_DIR / "paper_state.json"

def _new_paper_state():
    try:
        starting_balance = float(os.getenv("PAPER_BALANCE", "1000.0"))
    except (TypeError, ValueError) as exc:
        raise ValueError("PAPER_BALANCE must be a finite, non-negative number") from exc
    if not math.isfinite(starting_balance) or starting_balance < 0:
        raise ValueError("PAPER_BALANCE must be a finite, non-negative number")
    return {
        "balance": round(starting_balance, 4),
        "starting_balance": round(starting_balance, 4),
        "total_trades": 0,
        "closed_trades": 0,
        "wins": 0,
        "losses": 0,
        "realized_pnl": 0.0,
        "open_orders": {},
    }

def load_paper_state():
    if not PAPER_STATE_FILE.exists():
        state = _new_paper_state()
        save_paper_state(state)
        return state

    try:
        state = json.loads(PAPER_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read paper-trading state: {exc}") from exc
    if not isinstance(state, dict):
        raise RuntimeError("Paper-trading state must be a JSON object")

    defaults = {
        "balance": 0.0,
        "starting_balance": 0.0,
        "total_trades": 0,
        "closed_trades": 0,
        "wins": 0,
        "losses": 0,
        "realized_pnl": 0.0,
        "open_orders": {},
    }
    for key, value in defaults.items():
        state.setdefault(key, value)
    try:
        state["balance"] = float(state["balance"])
        state["starting_balance"] = float(state["starting_balance"])
        state["realized_pnl"] = float(state["realized_pnl"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Paper-trading state contains an invalid balance") from exc
    if not all(math.isfinite(state[k]) for k in ("balance", "starting_balance", "realized_pnl")):
        raise RuntimeError("Paper-trading state contains a non-finite balance")
    for key in ("total_trades", "closed_trades", "wins", "losses"):
        try:
            state[key] = max(0, int(state[key]))
        except (TypeError, ValueError):
            state[key] = 0
    return state

def save_paper_state(state):
    PAPER_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_file = PAPER_STATE_FILE.with_suffix(PAPER_STATE_FILE.suffix + ".tmp")
    temp_file.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    temp_file.replace(PAPER_STATE_FILE)

def market_path(city_slug, date_str):
    return MARKETS_DIR / f"{city_slug}_{date_str}.json"

def load_market(city_slug, date_str):
    p = market_path(city_slug, date_str)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return None

def save_market(market):
    p = market_path(market["city"], market["date"])
    p.write_text(json.dumps(market, indent=2, ensure_ascii=False), encoding="utf-8")

def load_all_markets():
    markets = []
    for f in MARKETS_DIR.glob("*.json"):
        try:
            markets.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            pass
    return markets


def configure_storage_mode(paper: bool):
    """Keep paper balances, positions, and learning history away from live data."""
    global DATA_DIR, MARKETS_DIR, STATE_FILE, PAPER_STATE_FILE
    global LEARNING_DIR, TRADE_LOG, MODEL_FILE

    DATA_DIR = PAPER_DATA_DIR if paper else LIVE_DATA_DIR
    MARKETS_DIR = DATA_DIR / "markets"
    STATE_FILE = DATA_DIR / ("state.json" if paper else "state_v3.json")
    PAPER_STATE_FILE = PAPER_DATA_DIR / "paper_state.json"
    LEARNING_DIR = DATA_DIR / "learning"
    TRADE_LOG = LEARNING_DIR / "trade_log.json"
    MODEL_FILE = LEARNING_DIR / "model.json"

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MARKETS_DIR.mkdir(parents=True, exist_ok=True)
    LEARNING_DIR.mkdir(parents=True, exist_ok=True)


# Set paths for the environment mode (the CLI may set them again for --paper).
configure_storage_mode(PAPER)


def _decode_api_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, list) else []
        except json.JSONDecodeError:
            return []
    return []


def get_market_yes_result(market_id: str):
    """Return True/False only when Gamma reports a final Yes/No resolution."""
    if not market_id:
        return None
    try:
        response = requests.get(
            f"https://gamma-api.polymarket.com/markets/{market_id}",
            timeout=(4, 8),
        )
        response.raise_for_status()
        market = response.json()
        if not isinstance(market, dict):
            return None
        closed = market.get("closed") is True or str(market.get("closed", "")).lower() == "true"
        resolved = market.get("resolved") is True or str(market.get("resolved", "")).lower() == "true"
        if not (closed or resolved):
            return None

        outcomes = _decode_api_list(market.get("outcomes"))
        prices = _decode_api_list(market.get("outcomePrices"))
        if not prices:
            return None
        yes_index = next(
            (i for i, outcome in enumerate(outcomes) if str(outcome).strip().lower() == "yes"),
            0 if not outcomes and len(prices) == 2 else None,
        )
        if yes_index is None or yes_index >= len(prices):
            return None
        yes_price = float(prices[yes_index])
        if yes_price >= 0.99:
            return True
        if yes_price <= 0.01:
            return False
    except Exception as exc:
        warn(f"Paper settlement lookup failed for market {market_id}: {exc}")
    return None


def simulate_paper_fill(city_slug: str, loc: dict, date: str, end_date: str,
                        unit: str, signal: dict, state: dict):
    """Open a virtual Yes position; never calls the CLOB or blockchain."""
    cost = round(float(signal.get("cost", 0.0)), 4)
    shares = float(signal.get("shares", 0.0))
    price = float(signal.get("entry_price", 0.0))
    if cost <= 0 or shares <= 0 or not 0 < price < 1:
        return False, "invalid simulated fill parameters"
    if cost > float(state.get("balance", 0.0)) + 1e-8:
        return False, f"insufficient virtual cash (need ${cost:.2f}, have ${state.get('balance', 0.0):.2f})"

    market_record = load_market(city_slug, date) or {
        "city": city_slug,
        "city_name": loc["name"],
        "date": date,
        "unit": unit,
        "event_end_date": end_date,
        "status": "open",
        "position": None,
    }
    existing = market_record.get("position") or {}
    if existing.get("status") == "open":
        return False, "an open position already exists for this market"

    opened_at = datetime.now(timezone.utc).isoformat()
    market_id = str(signal.get("market_id", ""))
    market_record.update({
        "city": city_slug,
        "city_name": loc["name"],
        "date": date,
        "unit": unit,
        "event_end_date": end_date,
        "status": "open",
        "mode": "paper",
    })
    market_record["position"] = {
        **signal,
        "market_id": market_id,
        "order_id": f"PAPER-{market_id}-{int(time.time())}",
        "mode": "paper",
        "side": "YES",
        "unit": unit,
        "opened_at": opened_at,
        "status": "open",
        "closed_at": None,
        "close_reason": None,
        "exit_price": None,
        "pnl": None,
    }

    state["balance"] = round(float(state.get("balance", 0.0)) - cost, 4)
    state["total_trades"] = int(state.get("total_trades", 0)) + 1
    save_market(market_record)
    save_paper_state(state)
    return True, ""


def settle_paper_positions(state: dict = None) -> int:
    """Settle expired paper positions after Gamma publishes a final outcome."""
    state = state if state is not None else load_paper_state()
    settled = 0
    for market_record in load_all_markets():
        position = market_record.get("position") or {}
        if position.get("status") != "open" or position.get("mode", "paper") != "paper":
            continue
        end_date = position.get("event_end_date") or market_record.get("event_end_date", "")
        if end_date and hours_to_resolution(end_date) > 0:
            continue

        market_id = str(position.get("market_id", ""))
        yes_won = get_market_yes_result(market_id)
        if yes_won is None:
            continue
        side = str(position.get("side", "YES")).upper()
        won = yes_won if side == "YES" else not yes_won
        cost = round(float(position.get("cost", 0.0)), 4)
        shares = float(position.get("shares", 0.0))
        if shares <= 0:
            entry_price = float(position.get("entry_price", 0.0))
            shares = cost / entry_price if entry_price > 0 else 0.0
        payout = round(shares, 4) if won else 0.0
        pnl = round(payout - cost, 4)

        state["balance"] = round(float(state.get("balance", 0.0)) + payout, 4)
        state["closed_trades"] = int(state.get("closed_trades", 0)) + 1
        state["wins"] = int(state.get("wins", 0)) + int(won)
        state["losses"] = int(state.get("losses", 0)) + int(not won)
        state["realized_pnl"] = round(float(state.get("realized_pnl", 0.0)) + pnl, 4)

        position.update({
            "status": "closed",
            "outcome": "win" if won else "loss",
            "closed_at": datetime.now(timezone.utc).isoformat(),
            "close_reason": "market_resolved",
            "exit_price": 1.0 if won else 0.0,
            "payout": payout,
            "pnl": pnl,
        })
        market_record["status"] = "resolved"
        save_market(market_record)
        save_paper_state(state)
        try:
            record_trade(
                city_slug=market_record.get("city", "unknown"),
                bucket_low=float(position.get("bucket_low", 0)),
                bucket_high=float(position.get("bucket_high", 0)),
                outcome="win" if won else "loss",
                pnl=pnl,
                cost=cost,
                kelly=float(position.get("kelly", 0.0)),
                ev=float(position.get("ev", 0.0)),
                market_id=market_id,
            )
        except Exception as exc:
            warn(f"Could not update paper learning history: {exc}")
        send_telegram(
            f"📄 <b>PAPER settled</b> — {market_record.get('city_name', market_record.get('city', 'market'))} "
            f"{market_record.get('date', '')}\n"
            f"Result: <b>{'WIN' if won else 'LOSS'}</b> | PnL: <b>${pnl:+.2f}</b> | "
            f"Virtual cash: <b>${state['balance']:.2f}</b>"
        )
        settled += 1
    return settled

# =============================================================================
# SIGMA (weather forecast uncertainty)
# =============================================================================

SIGMA_F = 2.0

def get_sigma(city_slug, unit="F"):
    # Flat sigma for now; calibration can be added later.
    # SIGMA_F is in °F, so °C markets use the same uncertainty expressed in °C.
    return SIGMA_F if unit == "F" else round(SIGMA_F * 5 / 9, 4)

# =============================================================================
# OPEN POSITIONS from CLOB
# =============================================================================

def get_clob_positions():
    """Get all open orders/positions from CLOB."""
    if PAPER:
        return []
    clob = get_clob()
    try:
        orders = clob.get_orders()
        return orders if orders else []
    except Exception as e:
        warn(f"Failed to fetch CLOB orders: {e}")
        return []

# =============================================================================
# SCAN & TRADE (one shot)
# =============================================================================

def scan_and_trade():
    """
    One-shot scan: fetch signals and either simulate fills or place live orders.
    Returns (new_trades, errors). Paper mode is isolated from live account data.
    """
    if PAPER:
        state = load_paper_state()
        settled = settle_paper_positions(state)
        balance = float(state.get("balance", 0.0))
        if settled:
            info(f"Settled {settled} paper position(s).")
    else:
        state = load_state()
        balance = get_usdc_balance(WALLET)
        if balance != state.get("balance"):
            state["balance"] = balance
            save_state(state)

    mode_label = "PAPER TRADING" if PAPER else "LIVE"
    print(f"\n{C.BOLD}{C.CYAN}🌤  Weather Trading Bot v3 — {mode_label}{C.RESET}")
    print("=" * 60)
    if PAPER:
        print("  Wallet:       not used (paper mode)")
        print(f"  Virtual cash: ${balance:.4f}")
    else:
        print(f"  Wallet:       {WALLET[:8]}...{WALLET[-4:]}")
        print(f"  USDC.e:       ${balance:.4f}")
        print(f"  POL balance:  {get_pol_balance(WALLET):.4f} POL")
    print(f"  Max bet:      ${MAX_BET} | Min EV: {MIN_EV*100:.0f}%")
    print()

    new_trades = 0
    errors = []

    # Collect city market data for Telegram report (top signals)
    city_market_data = []

    for city_slug, loc in LOCATIONS.items():
        print(f"  -> {loc['name']}...", end=" ", flush=True)
        unit_sym = "F"

        try:
            # --- Step 1: Fetch forecasts ---
            t0 = time.time()
            dates = city_dates(city_slug, 4)
            forecasts = get_forecast_snapshot(city_slug, dates)
            info(f"[{loc['name']}] forecast loaded in {time.time()-t0:.1f}s")

            time.sleep(0.3)
        except Exception as e:
            print(f"error ({e})")
            continue

        # --- Step 2: Find signal per date ---
        city_found_signal = False
        for i, date in enumerate(dates):
            horizon = f"D+{i}"
            existing_record = load_market(city_slug, date)
            existing_position = (existing_record or {}).get("position") or {}
            if existing_position.get("status") == "open":
                skip(f"{loc['name']} {horizon}: position already open")
                city_found_signal = True
                continue

            t0 = time.time()
            try:
                event = get_polymarket_event(
                    city_slug,
                    MONTHS[datetime.strptime(date, "%Y-%m-%d").month - 1],
                    datetime.strptime(date, "%Y-%m-%d").day,
                    datetime.strptime(date, "%Y-%m-%d").year
                )
                info(f"  [{loc['name']} D+{i}] event fetched in {time.time()-t0:.1f}s")
            except Exception as e:
                warn(f"Polymarket error for {loc['name']} D+{i}: {e}")
                continue

            if not event:
                continue

            forecastsnap = forecasts.get(date, {})
            forecast_temp = forecastsnap.get("temp")
            best_source = forecastsnap.get("source", "ecmwf")
            if forecast_temp is None:
                continue
            forecast_temp = float(forecast_temp)

            end_date = event.get("endDate", "")
            hours = hours_to_resolution(end_date) if end_date else 0

            # --- Unit handling: convert the forecast to the market's unit ---
            mkt_unit = loc.get("unit", "F")
            for _m in event.get("markets", []):
                _u = market_unit(_m.get("question", ""))
                if _u:
                    mkt_unit = _u
                    break
            if mkt_unit != loc.get("unit", "F"):
                forecast_temp = round(to_unit(forecast_temp, loc.get("unit", "F"), mkt_unit), 1)
            unit_sym = mkt_unit

            if hours < MIN_HOURS or hours > MAX_HOURS:
                continue

            # Parse all outcome buckets from Polymarket
            outcomes = []
            for market in event.get("markets", []):
                question = market.get("question", "")
                mid = str(market.get("id", ""))
                volume = float(market.get("volume", 0))
                rng = parse_temp_range(question)
                if not rng:
                    continue
                if market.get("closed") is True or market.get("acceptingOrders") is False:
                    continue
                try:
                    # outcomePrices is [Yes, No] (not bid/ask); the Yes order book
                    # is bestBid/bestAsk. Without a book quote, fall back to the Yes price.
                    names = [str(n).strip().lower() for n in _decode_api_list(market.get("outcomes"))]
                    yes_idx = names.index("yes") if "yes" in names else 0
                    prices = _decode_api_list(market.get("outcomePrices"))
                    yes_price = float(prices[yes_idx])
                    ask = float(market["bestAsk"]) if market.get("bestAsk") is not None else yes_price
                    bid = float(market["bestBid"]) if market.get("bestBid") is not None else 0.0
                    token_ids = _decode_api_list(market.get("clobTokenIds"))
                    yes_token = str(token_ids[yes_idx]) if len(token_ids) > yes_idx else ""
                except Exception:
                    continue
                outcomes.append({
                    "question": question,
                    "market_id": mid,
                    "token_id": yes_token,
                    "range": rng,
                    "bid": round(bid, 4),
                    "ask": round(ask, 4),
                    "price": round(yes_price, 4),
                    "spread": round(ask - bid, 4),
                    "volume": round(volume, 0),
                })

            if not outcomes:
                continue

            # Guard against invalid API readings
            if forecast_temp < -60 or forecast_temp > 140:
                warn(f"  ⚠️  Invalid forecast temp {forecast_temp} — skipping")
                break

            # Skip sentinel/unbounded bucket ranges (t_high=999 or t_low=-999 from Polymarket)
            sentinel_buckets = [(o["range"][0], o["range"][1]) for o in outcomes
                                 if o["range"][0] == -999 or o["range"][1] == 999]
            if sentinel_buckets:
                info(f"  ⚠️  Sentinel buckets detected — ignoring for EV calculation")

            # Store the converted temperature/unit so Telegram uses the same units as the market.
            market_forecastsnap = {**forecastsnap, "temp": forecast_temp, "unit": unit_sym}
            city_market_data.append((city_slug, loc, outcomes, market_forecastsnap, horizon, end_date, date))

            sigma = get_sigma(city_slug, unit_sym)
            best_signal = None

            # Find the bucket that matches our forecast
            for o in outcomes:
                t_low, t_high = o["range"]
                # Skip unbounded sentinel buckets from Polymarket
                if t_low == -999 or t_high == 999:
                    continue
                if not in_bucket(forecast_temp, t_low, t_high):
                    continue

                volume = o["volume"]
                ask = o["ask"]
                spread = o["spread"]

                if volume < MIN_VOLUME:
                    continue
                if ask >= MAX_PRICE:
                    continue
                if spread > MAX_SLIPPAGE:
                    continue

                # Calculate probability FIRST (needed for Kelly and EV)
                p = bucket_prob(forecast_temp, t_low, t_high, sigma)

                # Use adaptive EV floor and Kelly from self-learning
                adaptive_ev_floor = get_adjusted_ev_floor()
                base_kelly = calc_kelly(p, ask)
                adjusted_kelly = get_adjusted_kelly(base_kelly)

                ev = calc_ev(p, ask)
                if ev < adaptive_ev_floor:
                    continue

                size = bet_size(adjusted_kelly, balance)
                if size < MIN_BET:
                    continue

                shares = round(size / ask, 2)

                best_signal = {
                    "market_id": o["market_id"],
                    "token_id": o["token_id"],
                    "question": o["question"],
                    "bucket_low": t_low,
                    "bucket_high": t_high,
                    "entry_price": ask,
                    "bid": o["bid"],
                    "spread": spread,
                    "shares": shares,
                    "cost": round(shares * ask, 4),
                    "p": round(p, 4),
                    "ev": round(ev, 4),
                    "kelly": round(adjusted_kelly, 4),
                    "forecast_temp": forecast_temp,
                    "forecast_src": best_source,
                    "sigma": sigma,
                    "volume": volume,
                }
                break  # Only one bucket per market

            if best_signal:
                city_found_signal = True
                bucket_label = f"{best_signal['bucket_low']}-{best_signal['bucket_high']}{unit_sym}"
                print(f"\n  {C.BOLD}📍 {loc['name']} {horizon} — {date}{C.RESET}")
                print(f"  {C.CYAN}  Forecast: {forecast_temp}{unit_sym} ({best_source}) | {bucket_label}{C.RESET}")
                print(f"  {C.GREEN}  ✅ BUY SIGNAL | ${best_signal['cost']:.2f} @ ${best_signal['entry_price']:.3f} | "
                      f"EV {best_signal['ev']:+.2f} | Kel {best_signal['kelly']:.2f}{C.RESET}")

                # --- PAPER TRADING: local virtual fill; no CLOB or blockchain call ---
                if PAPER:
                    filled, reason = simulate_paper_fill(
                        city_slug=city_slug,
                        loc=loc,
                        date=date,
                        end_date=end_date,
                        unit=unit_sym,
                        signal=best_signal,
                        state=state,
                    )
                    if not filled:
                        skip(f"[PAPER] {reason}")
                        continue
                    new_trades += 1
                    balance = float(state["balance"])
                    live(f"  [PAPER] BUY {loc['name']} {horizon} | {bucket_label} @ ${best_signal['entry_price']:.3f} "
                         f"| EV {best_signal['ev']:+.2f} | ${best_signal['cost']:.2f} | cash virtual ${balance:.2f}")
                    tg_signal(
                        city=loc["name"], horizon=horizon, date=date,
                        bucket_label=bucket_label, forecast_temp=best_signal["forecast_temp"],
                        entry_price=best_signal["entry_price"], cost=best_signal["cost"],
                        ev=best_signal["ev"], kelly=best_signal["kelly"],
                        success=True, paper=True, unit=unit_sym,
                    )
                    continue

                # --- EXECUTE REAL ORDER ---
                result = place_buy_order(
                    market_id=best_signal["market_id"],
                    token_id=best_signal["token_id"],
                    price=best_signal["entry_price"],
                    shares=best_signal["shares"],
                    private_key=PK,
                    wallet=WALLET,
                )

                if result["success"]:
                    new_trades += 1
                    state["total_trades"] += 1
                    balance -= best_signal["cost"]

                    # Record trade for self-learning (outcome='pending' until resolved)
                    record_trade(
                        city_slug=city_slug,
                        bucket_low=best_signal["bucket_low"],
                        bucket_high=best_signal["bucket_high"],
                        outcome="pending",
                        pnl=0.0,   # will be updated when market resolves
                        cost=best_signal["cost"],
                        kelly=best_signal["kelly"],
                        ev=best_signal["ev"],
                    )

                    live(f"  [LIVE] BUY {loc['name']} {horizon} | {bucket_label} @ ${best_signal['entry_price']:.3f} "
                         f"| EV {best_signal['ev']:+.2f} | ${best_signal['cost']:.2f}")

                    # Save to market record
                    mkt_record = load_market(city_slug, date) or {
                        "city": city_slug,
                        "city_name": loc["name"],
                        "date": date,
                        "unit": unit_sym,
                        "event_end_date": end_date,
                        "status": "open",
                        "position": None,
                    }
                    mkt_record["position"] = {
                        **best_signal,
                        "unit": unit_sym,
                        "order_id": result.get("order_id"),
                        "opened_at": datetime.now(timezone.utc).isoformat(),
                        "status": "open",
                        "closed_at": None,
                        "close_reason": None,
                        "exit_price": None,
                        "pnl": None,
                    }
                    save_market(mkt_record)

                    # Telegram notification — success
                    tg_signal(
                        city=loc["name"], horizon=horizon, date=date,
                        bucket_label=bucket_label, forecast_temp=best_signal["forecast_temp"],
                        entry_price=best_signal["entry_price"], cost=best_signal["cost"],
                        ev=best_signal["ev"], kelly=best_signal["kelly"],
                        success=True, unit=unit_sym,
                    )
                else:
                    errors.append(f"{loc['name']} {horizon}: {result['reason']}")
                    warn(f"  ❌ Order failed: {result['reason']}")

                    # Telegram notification — failure
                    tg_signal(
                        city=loc["name"], horizon=horizon, date=date,
                        bucket_label=bucket_label, forecast_temp=best_signal["forecast_temp"],
                        entry_price=best_signal["entry_price"], cost=best_signal.get("cost", 0),
                        ev=best_signal["ev"], kelly=best_signal["kelly"],
                        success=False, reason=result.get("reason", "unknown"), unit=unit_sym,
                    )
            else:
                # No signal — show why (skip sentinel buckets to avoid confusing EV)
                for o in outcomes:
                    t_low, t_high = o["range"]
                    if t_low == -999 or t_high == 999:
                        continue
                    if not in_bucket(forecast_temp, t_low, t_high):
                        continue
                    ask = o["ask"]
                    p = bucket_prob(forecast_temp, t_low, t_high, sigma)
                    ev = calc_ev(p, ask)
                    # Same filters, same order as the signal loop above
                    if o["volume"] < MIN_VOLUME:
                        why = f"volume ${o['volume']:.0f} < ${MIN_VOLUME}"
                    elif ask >= MAX_PRICE:
                        why = f"price >= ${MAX_PRICE}"
                    elif o["spread"] > MAX_SLIPPAGE:
                        why = f"spread {o['spread']:.3f} > {MAX_SLIPPAGE}"
                    elif ev < get_adjusted_ev_floor():
                        why = "EV below floor"
                    else:
                        why = f"bet below ${MIN_BET:.2f} minimum"
                    skip(f" {forecast_temp}{unit_sym} bucket {t_low}-{t_high}{unit_sym} @ ${ask:.3f} EV={ev:.2f} — skipped ({why})")
                    break

        # Print "ok" regardless of whether signal found
        if not city_found_signal:
            # Show first skip reason for this city
            print("ok", end="", flush=True)
        print()  # newline after city

    # Build top signals from this scan for Telegram
    top_signals = []
    for city_slug, loc, outcomes, forecastsnap, horizon, end_date, date in city_market_data:
        if not outcomes or not forecastsnap:
            continue
        forecast_temp = forecastsnap.get("temp")
        if forecast_temp is None:
            continue
        if forecast_temp < -40 or forecast_temp > 130:
            continue
        sigma = get_sigma(city_slug, forecastsnap.get("unit", loc.get("unit", "F")))
        for o in outcomes:
            t_low, t_high = o["range"]
            # Skip sentinel/unbounded buckets — they give false EV signals
            if t_low == -999 or t_high == 999:
                continue
            if not in_bucket(forecast_temp, t_low, t_high):
                continue
            p = bucket_prob(forecast_temp, t_low, t_high, sigma)
            ev = calc_ev(p, o["ask"])
            if ev > 0:
                top_signals.append({
                    "city": loc["name"],
                    "horizon": horizon,
                    "bucket": f"{t_low}-{t_high}°{forecastsnap.get('unit', loc.get('unit', 'F'))}",
                    "ev": ev,
                    "price": o["ask"],
                    "true_prob": p,
                })
    top_signals.sort(key=lambda x: x["ev"], reverse=True)

    # Open positions
    markets = load_all_markets()
    open_positions = [
        m for m in markets
        if m.get("position") and m["position"].get("status") == "open"
    ]

    # Save updated balance
    state["balance"] = round(balance, 4)
    if PAPER:
        save_paper_state(state)
    else:
        save_state(state)

    print(f"\n{'=' * 60}")
    print(f"  Scanned:    {len(LOCATIONS)} cities")
    print(f"  New trades: {C.GREEN}{new_trades}{C.RESET}")
    print(f"  Errors:     {len(errors)}")
    print(f"  Balance:    ${balance:.4f}")
    print(f"{'=' * 60}\n")

    # Telegram scan summary
    tg_scan_summary(new_trades=new_trades, errors=len(errors),
                    balance=balance, cities=len(LOCATIONS),
                    top_signals=top_signals,
                    open_positions=open_positions, paper=PAPER)

    return new_trades, errors

# =============================================================================
# STATUS
# =============================================================================

def show_status():
    """Show current balance, positions, and open orders."""
    if PAPER:
        state = load_paper_state()
        settled = settle_paper_positions(state)
        markets = load_all_markets()
        open_pos = [m for m in markets if m.get("position") and m["position"].get("status") == "open"]
        open_cost = sum(float(m["position"].get("cost", 0.0)) for m in open_pos)
        balance = float(state.get("balance", 0.0))
        equity_at_cost = balance + open_cost
        starting = float(state.get("starting_balance", 0.0))
        roi = (float(state.get("realized_pnl", 0.0)) / starting * 100) if starting > 0 else 0.0

        print(f"\n{C.BOLD}{C.CYAN}📊 Bot v3 — Status (PAPER){C.RESET}")
        print("=" * 60)
        print(f"  Virtual cash:    ${balance:.4f}")
        print(f"  Open exposure:   ${open_cost:.4f}")
        print(f"  Equity at cost:  ${equity_at_cost:.4f}")
        print(f"  Realized PnL:    ${float(state.get('realized_pnl', 0.0)):+.4f} ({roi:+.2f}%)")
        print(f"  Trades opened:   {state.get('total_trades', 0)}")
        print(f"  Trades settled:  {state.get('closed_trades', 0)} | W/L: {state.get('wins', 0)}/{state.get('losses', 0)}")
        if settled:
            print(f"  Just settled:    {settled}")
        if open_pos:
            print(f"\n  Open positions: {len(open_pos)}")
            for market in open_pos:
                pos = market["position"]
                unit = pos.get("unit", market.get("unit", "F"))
                label = f"{pos.get('bucket_low', '?')}-{pos.get('bucket_high', '?')}{unit}"
                print(f"    {market.get('city_name', market.get('city', '?'))} {market.get('date', '')} | {label} | "
                      f"entry ${float(pos.get('entry_price', 0)):.3f} | cost ${float(pos.get('cost', 0)):.2f}")
        else:
            print("\n  Open positions: 0")
        print("=" * 60 + "\n")
        return
    balance = get_usdc_balance(WALLET)
    pol_bal = get_pol_balance(WALLET)

    print(f"\n{C.BOLD}{C.CYAN}📊 Bot v3 — Status{C.RESET}")
    print("=" * 60)
    print(f"  Wallet:    {WALLET[:8]}...{WALLET[-4:]}")
    print(f"  USDC.e:    ${balance:.4f}")
    print(f"  POL:       {pol_bal:.4f}")
    print()

    # Open orders from CLOB
    orders = get_clob_positions()
    if orders:
        print(f"  Open orders: {len(orders)}")
        for o in orders:
            print(f"    {o.get('side','?')} {o.get('size','?')} @ ${o.get('price','?')} "
                  f"[{o.get('marketID','')[:16]}...]")
    else:
        print(f"  Open orders: 0")

    # Local market positions
    markets = load_all_markets()
    open_pos = [m for m in markets if m.get("position") and m["position"].get("status") == "open"]
    if open_pos:
        print(f"\n  Open positions (local): {len(open_pos)}")
        for m in open_pos:
            pos = m["position"]
            unit_sym = pos.get("unit", m.get("unit", "F"))
            label = f"{pos['bucket_low']}-{pos['bucket_high']}{unit_sym}"
            print(f"    {m['city_name']} {m['date']} | {label} | "
                  f"entry ${pos['entry_price']:.3f} | cost ${pos.get('cost',0):.2f}")
    else:
        print(f"\n  Open positions: 0")

    print(f"{'=' * 60}\n")

# =============================================================================
# MAIN LOOP
# =============================================================================

MONITOR_INTERVAL = 600   # 10 minutes between monitor cycles

def run_loop():
    mode_label = "PAPER TRADING" if PAPER else "LIVE"
    print(f"\n{C.BOLD}{C.CYAN}🌤  Weather Trading Bot v3 — {mode_label}{C.RESET}")
    print("=" * 60)
    if PAPER:
        state = load_paper_state()
        print("  Wallet:    not used (paper mode)")
        print(f"  Paper cash: ${float(state.get('balance', 0.0)):.2f}")
    else:
        print(f"  Wallet:    {WALLET[:8]}...{WALLET[-4:]}")
    print(f"  Cities:   {len(LOCATIONS)}")
    print(f"  Max bet:  ${MAX_BET} | Kelly fraction: {KELLY_FRAC}")
    print(f"  Min EV:   {MIN_EV*100:.0f}%")
    print(f"  Scan:     every {SCAN_INTERVAL//60} min")
    print(f"  Monitor:  every {MONITOR_INTERVAL//60} min")
    print()

    if PAPER:
        ok("PAPER TRADING mode — pulando approvals on-chain")
    else:
        # Check approvals on startup
        ok("Checking approvals...")
        ensure_approvals()

    last_full_scan = 0

    while True:
        now_ts = time.time()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if now_ts - last_full_scan >= SCAN_INTERVAL:
            print(f"[{now_str}] Full scan...")
            try:
                new_trades, errors = scan_and_trade()
                last_full_scan = time.time()
            except Exception as e:
                warn(f"Scan error: {e}")
                time.sleep(60)
                continue
        else:
            print(f"[{now_str}] Monitoring...")
            if PAPER:
                try:
                    settled = settle_paper_positions()
                    if settled:
                        info(f"Settled {settled} paper position(s).")
                except Exception as e:
                    warn(f"Monitor error: {e}")
            time.sleep(MONITOR_INTERVAL)

# =============================================================================
# CLI
# =============================================================================

if __name__ == "__main__":
    # Accept --paper before or after the command, or PAPER=1/true in the environment.
    cli_args = sys.argv[1:]
    paper_flag = "--paper" in cli_args
    cli_args = [arg for arg in cli_args if arg != "--paper"]
    PAPER = paper_flag or _env_flag("PAPER", False)
    configure_storage_mode(PAPER)

    if not PAPER and (not PK or not WALLET):
        print("ERROR: PK e WALLET sao obrigatorios (ou use --paper para simulacao).")
        sys.exit(1)

    cmd = cli_args[0] if cli_args else "scan"

    # Polymarket moved to CLOB V2 on 2026-04-28 (new exchange contracts, pUSD
    # collateral, py-clob-client-v2). The live path below still signs V1 orders
    # and approves USDC.e on the V1 exchanges, so it would only burn gas on
    # approvals and have every order rejected. Refuse until it is migrated.
    if not PAPER and cmd in ("run", "scan"):
        print("ERROR: modo live desativado — este bot ainda usa o CLOB V1 da Polymarket, "
              "desligado em 28/04/2026 (ordens V1 sao rejeitadas). "
              "Use --paper ate o caminho live ser migrado para o CLOB V2.")
        sys.exit(1)

    if cmd == "run":
        run_loop()
    elif cmd == "scan":
        scan_and_trade()
    elif cmd == "status":
        show_status()
    elif cmd == "cancel":
        if PAPER:
            print("PAPER mode: nenhuma ordem real foi enviada; cancelamento real desativado.")
        elif len(cli_args) > 1:
            if cli_args[1] == "--market" and len(cli_args) > 2:
                print("Per-market cancellation is not implemented; no orders were changed.")
            else:
                print("Usage: python bot_v3.py cancel [--paper]")
        else:
            count = cancel_all_orders()
            print(f"Cancelled {count} orders")
    else:
        print("Usage: python bot_v3.py [scan|run|status|cancel] [--paper]")
