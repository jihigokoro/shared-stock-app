import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import yfinance as yf
from flask import Flask, abort, jsonify, redirect, render_template, request, url_for
from flask_sqlalchemy import SQLAlchemy

app = Flask(__name__)

# Local: SQLite / Shared deployment: Supabase Postgres via DATABASE_URL.
database_url = os.getenv("DATABASE_URL", "sqlite:///shared_stocks.db")
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif database_url.startswith("postgresql://") and "+psycopg" not in database_url:
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_recycle": 300,
}
app.config["SECRET_KEY"] = os.getenv("FLASK_SECRET_KEY", "local-dev-only-change-me")

db = SQLAlchemy(app)

SHARE_KEY = os.getenv("SHARE_KEY", "").strip()
COOKIE_NAME = "shared_stocks_access"
TOKYO = ZoneInfo("Asia/Tokyo")


class Holding(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ticker = db.Column(db.String(20), nullable=False, unique=True)
    company_name = db.Column(db.String(120), nullable=True)
    shares = db.Column(db.Float, nullable=False)
    avg_price = db.Column(db.Float, nullable=False)
    last_price = db.Column(db.Float, nullable=True)
    prev_close = db.Column(db.Float, nullable=True)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=True)


with app.app_context():
    db.create_all()


def normalize_ticker(ticker: str) -> str:
    t = ticker.strip().upper()
    if t.endswith(".T"):
        return t
    # 7203 / 285A などの東証コード
    if 3 <= len(t) <= 6 and t.isalnum():
        return f"{t}.T"
    return t


def market_is_open_jst(now_jst: datetime) -> bool:
    """東証の通常取引時間かを判定。祝日は1分足が空になるので日足へフォールバック。"""
    if now_jst.weekday() >= 5:
        return False
    minutes = now_jst.hour * 60 + now_jst.minute
    morning = 9 * 60 <= minutes < 11 * 60 + 30
    afternoon = 12 * 60 + 30 <= minutes < 15 * 60 + 30
    return morning or afternoon


def fetch_company_name(tk, symbol: str):
    """会社名はquote metadata→Yahoo検索の順で補完。"""
    try:
        info = tk.get_info()
        if info:
            name = info.get("shortName") or info.get("longName") or info.get("displayName")
            if name:
                return str(name)
    except Exception:
        pass

    try:
        search = yf.Search(symbol, max_results=8, news_count=0)
        for q in getattr(search, "quotes", []) or []:
            if str(q.get("symbol", "")).upper() == symbol.upper():
                name = q.get("shortname") or q.get("longname") or q.get("name")
                if name:
                    return str(name)
    except Exception:
        pass

    return None


def fetch_quote(ticker: str):
    symbol = normalize_ticker(ticker)
    tk = yf.Ticker(symbol)
    now_jst = datetime.now(TOKYO)

    last_price = None
    prev_close = None

    # 終値と前日終値は日足を正とする。
    try:
        daily = tk.history(period="10d", interval="1d", auto_adjust=False)
        closes = daily["Close"].dropna().tolist() if not daily.empty else []
        if closes:
            last_price = float(closes[-1])
            if len(closes) >= 2:
                prev_close = float(closes[-2])
            else:
                prev_close = float(closes[-1])
    except Exception:
        pass

    # 取引時間中だけ1分足の最新値で現在値を上書きする。
    if market_is_open_jst(now_jst):
        try:
            intraday = tk.history(period="1d", interval="1m", auto_adjust=False, prepost=False)
            if not intraday.empty:
                close_series = intraday["Close"].dropna()
                if not close_series.empty:
                    last_price = float(close_series.iloc[-1])
        except Exception:
            pass

    # 最終フォールバック。日本株では優先ソースにしない。
    if last_price is None:
        try:
            fi = tk.fast_info
            lp = fi.get("last_price") if fi else None
            pc = fi.get("previous_close") if fi else None
            if lp is not None:
                last_price = float(lp)
            if pc is not None:
                prev_close = float(pc)
        except Exception:
            pass

    if prev_close is None and last_price is not None:
        prev_close = last_price

    name = fetch_company_name(tk, symbol)
    return symbol, name, last_price, prev_close


def access_ok() -> bool:
    if not SHARE_KEY:
        return True
    return request.cookies.get(COOKIE_NAME) == SHARE_KEY or request.args.get("key") == SHARE_KEY


@app.before_request
def protect_app():
    # Health check is intentionally public for hosting providers.
    if request.endpoint in {"health", "database_health", "static", "manifest", "sw"}:
        return None
    if not access_ok():
        abort(404)
    return None


@app.after_request
def remember_share_link(response):
    if SHARE_KEY and request.args.get("key") == SHARE_KEY:
        response.set_cookie(
            COOKIE_NAME,
            SHARE_KEY,
            max_age=60 * 60 * 24 * 365,
            httponly=True,
            secure=request.is_secure,
            samesite="Lax",
        )
    return response


@app.template_filter("jst")
def format_jst(value):
    if not value:
        return "未取得"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(TOKYO).strftime("%Y-%m-%d %H:%M")


@app.route("/")
def index():
    holdings = Holding.query.order_by(Holding.ticker).all()
    total_value = sum((h.last_price or 0) * h.shares for h in holdings)
    total_cost = sum(h.avg_price * h.shares for h in holdings)
    total_pl = total_value - total_cost
    total_pl_pct = (total_pl / total_cost * 100) if total_cost else 0
    day_pl = sum(((h.last_price or 0) - (h.prev_close or h.last_price or 0)) * h.shares for h in holdings)
    latest_update = max((h.updated_at for h in holdings if h.updated_at), default=None)
    return render_template(
        "index.html",
        holdings=holdings,
        total_value=total_value,
        total_pl=total_pl,
        total_pl_pct=total_pl_pct,
        day_pl=day_pl,
        latest_update=latest_update,
    )


@app.route("/register")
@app.route("/login")
def legacy_auth_redirect():
    return redirect(url_for("index"))


@app.route("/holding/add", methods=["POST"])
def add_holding():
    ticker = request.form["ticker"].strip().upper()
    shares = float(request.form["shares"])
    avg_price = float(request.form["avg_price"])
    if not ticker or shares <= 0 or avg_price < 0:
        return redirect(url_for("index"))

    symbol = normalize_ticker(ticker)
    existing = Holding.query.filter_by(ticker=symbol).first()
    if existing:
        existing.shares = shares
        existing.avg_price = avg_price
    else:
        db.session.add(Holding(ticker=symbol, shares=shares, avg_price=avg_price))
    db.session.commit()
    return redirect(url_for("index"))


@app.route("/holding/<int:holding_id>/delete", methods=["POST"])
def delete_holding(holding_id):
    h = db.session.get(Holding, holding_id)
    if not h:
        return jsonify({"ok": False}), 404
    db.session.delete(h)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/refresh", methods=["POST"])
def refresh_quotes():
    holdings = Holding.query.all()
    errors = []
    now = datetime.now(timezone.utc)

    for h in holdings:
        try:
            symbol, name, last_price, prev_close = fetch_quote(h.ticker)
            if last_price is None:
                raise RuntimeError("価格を取得できませんでした")
            h.ticker = symbol
            if name:
                h.company_name = name
            h.last_price = last_price
            h.prev_close = prev_close
            h.updated_at = now
        except Exception as exc:
            errors.append(f"{h.ticker}: {exc}")

    db.session.commit()
    return jsonify({"ok": True, "errors": errors})


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/health/db")
def database_health():
    # Read-only availability check; never return holdings or credentials.
    try:
        if db.engine.dialect.name != "postgresql":
            return jsonify({"ok": False}), 503
        db.session.execute(db.select(Holding.id).limit(1)).first()
        return jsonify({"ok": True})
    except Exception:
        app.logger.warning("Database health check failed", exc_info=False)
        return jsonify({"ok": False}), 503
    finally:
        db.session.remove()


@app.route("/manifest.webmanifest")
def manifest():
    return app.send_static_file("manifest.webmanifest")


@app.route("/sw.js")
def sw():
    return app.send_static_file("sw.js")


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_DEBUG") == "1")
