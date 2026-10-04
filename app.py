import os
from datetime import datetime, timezone
from functools import wraps

import yfinance as yf
from flask import Flask, abort, jsonify, make_response, redirect, render_template, request, url_for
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


def fetch_quote(ticker: str):
    symbol = normalize_ticker(ticker)
    tk = yf.Ticker(symbol)
    last_price = None
    prev_close = None

    try:
        fi = tk.fast_info
        if fi:
            lp = fi.get("last_price")
            pc = fi.get("previous_close")
            if lp is not None:
                last_price = float(lp)
            if pc is not None:
                prev_close = float(pc)
    except Exception:
        pass

    if last_price is None:
        try:
            hist = tk.history(period="5d", interval="1m", auto_adjust=False)
            if not hist.empty:
                last_price = float(hist["Close"].dropna().iloc[-1])
        except Exception:
            pass

    if prev_close is None:
        try:
            daily = tk.history(period="5d", interval="1d", auto_adjust=False)
            closes = daily["Close"].dropna().tolist() if not daily.empty else []
            if len(closes) >= 2:
                prev_close = float(closes[-2])
            elif len(closes) == 1:
                prev_close = float(closes[-1])
        except Exception:
            pass

    name = None
    try:
        info = tk.info
        name = info.get("shortName") or info.get("longName")
    except Exception:
        pass

    return symbol, name, last_price, prev_close


def access_ok() -> bool:
    if not SHARE_KEY:
        return True
    return request.cookies.get(COOKIE_NAME) == SHARE_KEY or request.args.get("key") == SHARE_KEY


def protected(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not access_ok():
            abort(404)
        return view(*args, **kwargs)
    return wrapped


@app.before_request
def protect_app():
    # Health check is intentionally public for hosting providers.
    if request.endpoint in {"health", "static", "manifest", "sw"}:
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
            h.company_name = name or h.company_name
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


@app.route("/manifest.webmanifest")
def manifest():
    return app.send_static_file("manifest.webmanifest")


@app.route("/sw.js")
def sw():
    return app.send_static_file("sw.js")


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_DEBUG") == "1")
