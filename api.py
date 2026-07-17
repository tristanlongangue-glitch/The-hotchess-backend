"""
The Hot Chess — Backend API (hostable version)

Endpoints:
  POST /v1/codes/generate   { order_id, store_domain } -> { code }
  POST /v1/codes/validate   { code }                   -> { valid: true/false, reason }
  POST /v1/codes/activate   { code }                   -> { status }
  GET  /v1/reports/<store_domain>?commission=2.50      -> monthly report JSON
  GET  /health                                          -> simple uptime check
"""

import sqlite3
import secrets
import string
from datetime import datetime, timezone
from flask import Flask, request, jsonify

app = Flask(__name__)
DB_PATH = "codes.db"


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


@app.route("/v1/codes/generate", methods=["OPTIONS"])
@app.route("/v1/codes/activate", methods=["OPTIONS"])
def handle_preflight():
    return "", 204


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS codes (
            code TEXT PRIMARY KEY,
            store_domain TEXT NOT NULL,
            order_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            activated_at TEXT,
            status TEXT NOT NULL DEFAULT 'not_activated',
            UNIQUE(store_domain, order_id)
        )
    """)
    conn.commit()
    conn.close()


def generate_unique_code(conn):
    alphabet = string.ascii_uppercase + string.digits
    while True:
        suffix = "".join(secrets.choice(alphabet) for _ in range(6))
        code = f"HC-{suffix}"
        existing = conn.execute("SELECT 1 FROM codes WHERE code = ?", (code,)).fetchone()
        if not existing:
            return code


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})


@app.route("/v1/codes/generate", methods=["POST"])
def generate_code():
    data = request.get_json(force=True) or {}
    order_id = data.get("order_id")
    store_domain = data.get("store_domain")
    if not order_id or not store_domain:
        return jsonify({"error": "order_id and store_domain are required"}), 400

    conn = get_db()
    existing = conn.execute(
        "SELECT code FROM codes WHERE store_domain = ? AND order_id = ?",
        (store_domain, order_id),
    ).fetchone()
    if existing:
        conn.close()
        return jsonify({"code": existing["code"]})

    code = generate_unique_code(conn)
    conn.execute(
        "INSERT INTO codes (code, store_domain, order_id, created_at) VALUES (?, ?, ?, ?)",
        (code, store_domain, order_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    return jsonify({"code": code})


@app.route("/v1/codes/validate", methods=["POST", "OPTIONS"])
def validate_code():
    if request.method == "OPTIONS":
        return "", 204

    data = request.get_json(force=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"valid": False, "reason": "no_code_provided"}), 400

    conn = get_db()
    record = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()
    conn.close()

    if not record:
        return jsonify({"valid": False, "reason": "not_found"})
    if record["activated_at"] is not None:
        return jsonify({"valid": False, "reason": "already_used"})
    return jsonify({"valid": True})


@app.route("/v1/codes/activate", methods=["POST"])
def activate_code():
    data = request.get_json(force=True) or {}
    code = data.get("code")
    if not code:
        return jsonify({"error": "code is required"}), 400

    conn = get_db()
    record = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()
    if not record:
        conn.close()
        return jsonify({"error": "code not found"}), 404
    if record["activated_at"] is not None:
        conn.close()
        return jsonify({"error": "code already activated"}), 409

    conn.execute(
        "UPDATE codes SET activated_at = ?, status = 'activated_not_subscribed' WHERE code = ?",
        (datetime.now(timezone.utc).isoformat(), code),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "activated"})


@app.route("/v1/reports/<store_domain>", methods=["GET"])
def monthly_report(store_domain):
    commission = float(request.args.get("commission", 2.50))
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM codes WHERE store_domain = ?", (store_domain,)
    ).fetchall()
    conn.close()

    report_rows = []
    total = 0.0
    for r in rows:
        owed = commission if r["status"].startswith("active_month") else 0.0
        total += owed
        report_rows.append({
            "code": r["code"],
            "order_id": r["order_id"],
            "activated_at": r["activated_at"],
            "status": r["status"],
            "commission_due": round(owed, 2),
        })
    return jsonify({"store_domain": store_domain, "rows": report_rows, "total_commission_due": round(total, 2)})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
