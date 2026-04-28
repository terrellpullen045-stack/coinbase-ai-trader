from flask import Flask, request, jsonify
from dotenv import load_dotenv
from coinbase.rest import RESTClient
from uuid import uuid4
from datetime import date
import os
import time
import json
import threading

load_dotenv()

app = Flask(__name__)

client = RESTClient(
    api_key=os.getenv("COINBASE_API_KEY"),
    api_secret=os.getenv("COINBASE_API_SECRET")
)

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
LIVE_TRADING = os.getenv("LIVE_TRADING", "false").lower() == "true"

MAX_TRADE_USD = float(os.getenv("MAX_TRADE_USD", "5"))
ALLOWED_SYMBOLS = os.getenv("ALLOWED_SYMBOLS", "BTC-USD").split(",")
MIN_CONFIDENCE = float(os.getenv("MIN_CONFIDENCE", "80"))

STOP_LOSS_PERCENT = float(os.getenv("STOP_LOSS_PERCENT", "2"))
TAKE_PROFIT_PERCENT = float(os.getenv("TAKE_PROFIT_PERCENT", "0"))
TRAILING_STOP_PERCENT = float(os.getenv("TRAILING_STOP_PERCENT", "1.5"))

MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "5"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "2"))
MAX_DAILY_LOSS_PERCENT = float(os.getenv("MAX_DAILY_LOSS_PERCENT", "3"))

COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "300"))
MONITOR_SECONDS = int(os.getenv("MONITOR_SECONDS", "5"))

STATE_FILE = "bot_state.json"
TRADE_LOG_FILE = "trade_log.json"
STOP_FILE = "STOP_TRADING.txt"


def load_state():
    default_state = {
        "date": str(date.today()),
        "trades_today": 0,
        "last_trade_time": 0,
        "daily_pnl_percent": 0,
        "positions": {}
    }

    if not os.path.exists(STATE_FILE):
        return default_state

    try:
        with open(STATE_FILE, "r") as f:
            state = json.load(f)
    except Exception:
        return default_state

    if state.get("date") != str(date.today()):
        state["date"] = str(date.today())
        state["trades_today"] = 0
        state["daily_pnl_percent"] = 0

    if "positions" not in state:
        state["positions"] = {}

    if "daily_pnl_percent" not in state:
        state["daily_pnl_percent"] = 0

    return state


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def log_trade(data):
    logs = []

    if os.path.exists(TRADE_LOG_FILE):
        try:
            with open(TRADE_LOG_FILE, "r") as f:
                logs = json.load(f)
        except Exception:
            logs = []

    logs.append(data)

    with open(TRADE_LOG_FILE, "w") as f:
        json.dump(logs, f, indent=2)


def get_price(symbol):
    product = client.get_product(symbol)
    product_dict = product.to_dict() if hasattr(product, "to_dict") else product
    return float(product_dict["price"])


def daily_loss_hit(state):
    return state.get("daily_pnl_percent", 0) <= -abs(MAX_DAILY_LOSS_PERCENT)


def sell_position(symbol, reason, state):
    position = state["positions"].get(symbol)

    if not position:
        print(f"NO POSITION TO SELL: {symbol}", flush=True)
        return {"status": "no_position"}

    current_price = get_price(symbol)
    entry_price = float(position["entry_price"])
    base_size = str(position["base_size"])

    pnl_percent = ((current_price - entry_price) / entry_price) * 100

    print(
        f"EXIT SIGNAL: SELL {symbol} | reason={reason} | pnl={pnl_percent:.2f}%",
        flush=True
    )

    if LIVE_TRADING:
        order = client.market_order_sell(
            client_order_id=str(uuid4()),
            product_id=symbol,
            base_size=base_size
        )

        order_dict = order.to_dict() if hasattr(order, "to_dict") else order
        print("SELL ORDER RESPONSE:", order_dict, flush=True)

        if not order_dict.get("success"):
            return order_dict
    else:
        print("TEST MODE: no real Coinbase SELL placed", flush=True)
        order_dict = {"success": True, "test_mode": True}

    state["daily_pnl_percent"] = state.get("daily_pnl_percent", 0) + pnl_percent

    log_trade({
        "symbol": symbol,
        "side": "SELL",
        "reason": reason,
        "entry_price": entry_price,
        "exit_price": current_price,
        "pnl_percent": pnl_percent,
        "live": LIVE_TRADING,
        "time": time.time()
    })

    del state["positions"][symbol]
    save_state(state)

    return order_dict


def check_exits(state):
    for symbol, position in list(state["positions"].items()):
        current_price = get_price(symbol)

        entry_price = float(position["entry_price"])
        stop_price = float(position["stop_price"])
        take_profit_price = float(position.get("take_profit_price", 0))
        high_price = float(position.get("high_price", entry_price))

        if current_price > high_price:
            high_price = current_price
            position["high_price"] = high_price

        trailing_stop_price = high_price * (1 - TRAILING_STOP_PERCENT / 100)

        if trailing_stop_price > stop_price:
            print(
                f"TRAILING STOP UPDATED: {symbol} "
                f"{stop_price} -> {trailing_stop_price}",
                flush=True
            )
            position["stop_price"] = trailing_stop_price
            stop_price = trailing_stop_price
            save_state(state)

        print(
            f"CHECK EXIT: {symbol} price={current_price} "
            f"entry={entry_price} high={high_price} "
            f"stop={stop_price} take_profit={take_profit_price}",
            flush=True
        )

        if current_price <= stop_price:
            sell_position(symbol, "TRAILING_STOP_OR_STOP_LOSS", state)

        elif TAKE_PROFIT_PERCENT > 0 and current_price >= take_profit_price:
            sell_position(symbol, "TAKE_PROFIT", state)


def monitor_positions():
    while True:
        try:
            state = load_state()

            if state["positions"]:
                print("MONITORING POSITIONS...", flush=True)
                check_exits(state)

        except Exception as e:
            print("MONITOR ERROR:", e, flush=True)

        time.sleep(MONITOR_SECONDS)


@app.route("/")
def status():
    state = load_state()

    return jsonify({
        "status": "running",
        "live_trading": LIVE_TRADING,
        "allowed_symbols": ALLOWED_SYMBOLS,
        "max_trade_usd": MAX_TRADE_USD,
        "min_confidence": MIN_CONFIDENCE,
        "stop_loss_percent": STOP_LOSS_PERCENT,
        "take_profit_percent": TAKE_PROFIT_PERCENT,
        "trailing_stop_percent": TRAILING_STOP_PERCENT,
        "max_trades_per_day": MAX_TRADES_PER_DAY,
        "max_open_positions": MAX_OPEN_POSITIONS,
        "max_daily_loss_percent": MAX_DAILY_LOSS_PERCENT,
        "daily_pnl_percent": state.get("daily_pnl_percent", 0),
        "trades_today": state.get("trades_today", 0),
        "positions": state.get("positions", {})
    })


@app.route("/webhook", methods=["POST"])
def webhook():
    print("WEBHOOK RECEIVED", flush=True)

    state = load_state()

    data = request.get_json(force=True, silent=True)
    print("DATA:", data, flush=True)

    if not data:
        return jsonify({"error": "No JSON"}), 400

    if data.get("secret") != WEBHOOK_SECRET:
        print("BLOCKED: wrong secret", flush=True)
        return jsonify({"error": "Wrong secret"}), 403

    action = data.get("action")

    if action == "STOP":
        open(STOP_FILE, "w").close()
        print("EMERGENCY STOP ENABLED", flush=True)
        return jsonify({"status": "trading_stopped"}), 200

    if action == "RESUME":
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)
        print("TRADING RESUMED", flush=True)
        return jsonify({"status": "trading_resumed"}), 200

    if os.path.exists(STOP_FILE):
        print("BLOCKED: emergency stop file exists", flush=True)
        return jsonify({"status": "emergency_stop_active"}), 403

    symbol = data.get("symbol")
    confidence = float(data.get("confidence", 0))

    if symbol not in ALLOWED_SYMBOLS:
        print(f"BLOCKED: symbol not allowed: {symbol}", flush=True)
        return jsonify({"error": "Symbol not allowed"}), 400

    if action not in ["BUY", "SELL"]:
        print(f"BLOCKED: invalid action: {action}", flush=True)
        return jsonify({"error": "Invalid action"}), 400

    if daily_loss_hit(state):
        print("SKIPPED: daily loss limit hit", flush=True)
        return jsonify({"status": "daily_loss_limit_hit"}), 200

    if confidence < MIN_CONFIDENCE:
        print("SKIPPED: confidence too low", flush=True)
        return jsonify({"status": "skipped_low_confidence"}), 200

    if state["trades_today"] >= MAX_TRADES_PER_DAY:
        print("SKIPPED: max trades reached", flush=True)
        return jsonify({"status": "max_trades_reached"}), 200

    if time.time() - state["last_trade_time"] < COOLDOWN_SECONDS:
        print("SKIPPED: cooldown active", flush=True)
        return jsonify({"status": "cooldown_active"}), 200

    print(f"TRADE SIGNAL: {action} {symbol} | confidence={confidence}", flush=True)

    try:
        current_price = get_price(symbol)

        if action == "BUY":
            if symbol in state["positions"]:
                print("SKIPPED: already in position", flush=True)
                return jsonify({"status": "already_in_position"}), 200

            if len(state["positions"]) >= MAX_OPEN_POSITIONS:
                print("SKIPPED: max open positions reached", flush=True)
                return jsonify({"status": "max_open_positions_reached"}), 200

            estimated_base_size = MAX_TRADE_USD / current_price

            if LIVE_TRADING:
                order = client.market_order_buy(
                    client_order_id=str(uuid4()),
                    product_id=symbol,
                    quote_size=str(MAX_TRADE_USD)
                )

                order_dict = order.to_dict() if hasattr(order, "to_dict") else order
                print("BUY ORDER RESPONSE:", order_dict, flush=True)

                if not order_dict.get("success"):
                    return jsonify(order_dict), 400
            else:
                print("TEST MODE: no real Coinbase BUY placed", flush=True)

            state["positions"][symbol] = {
                "entry_price": current_price,
                "base_size": estimated_base_size,
                "high_price": current_price,
                "stop_price": current_price * (1 - STOP_LOSS_PERCENT / 100),
                "take_profit_price": current_price * (1 + TAKE_PROFIT_PERCENT / 100),
                "opened_at": time.time()
            }

            log_trade({
                "symbol": symbol,
                "side": "BUY",
                "entry_price": current_price,
                "base_size": estimated_base_size,
                "live": LIVE_TRADING,
                "time": time.time()
            })

        elif action == "SELL":
            sell_position(symbol, "SIGNAL_SELL", state)

        state["trades_today"] += 1
        state["last_trade_time"] = time.time()
        save_state(state)

    except Exception as e:
        print("ERROR:", e, flush=True)
        return jsonify({"error": str(e)}), 500

    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    threading.Thread(target=monitor_positions, daemon=True).start()

    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
