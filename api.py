"""
The Hot Chess — Backend API (hostable version)

Endpoints:
 POST /v1/codes/generate { order_id, store_domain } -> { code }
 POST /v1/codes/validate { code } -> { valid: true/false, reason }
 POST /v1/codes/claim { code } -> { status }                  [game site calls at claim time]
 POST /v1/webhooks/stripe                                      [Stripe calls this directly]
 GET  /v1/reports/<store_domain>?commission=2.50 -> monthly report JSON
 GET  /health -> simple uptime check

STATUS MODEL (three real stages, replaces old binary):
 not_claimed   -> code generated, not yet redeemed on the game site
 claimed       -> redeemed for credits on the game site. NOT commission-eligible.
 trial_started -> customer picked a plan + entered a card (Stripe checkout.session.completed).
                  NOT commission-eligible (trial hasn't been charged yet).
 active_payer  -> at least one REAL Stripe charge succeeded (invoice.payment_succeeded,
                  amount_paid > 0). THE ONLY commission-eligible state. Commission is owed
                  for the first 3 months paid (cap $7.50/customer at $2.50/month).
"""

import os
import sqlite3
import secrets
import string
from datetime import datetime, timezone

import stripe
from flask import Flask, request, jsonify, Response
from markupsafe import escape

app = Flask(__name__)
DB_PATH = "codes.db"

# Set this in Render's environment variables (Loïc's Stripe Dashboard -> Developers ->
# Webhooks -> the endpoint -> "Signing secret"). Without it, incoming webhooks are rejected.
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

# Set this in Render's environment variables too — a password only you know. Required to
# mint/rotate partner dashboard links and to view the raw internal report. Pick a long
# random string (e.g. from a password generator), not a real word.
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "")

# Commission is only owed for the first N months of a subscription.
COMMISSION_MONTH_CAP = 3


def check_admin(req):
    """Returns True if the request carries the correct admin secret (header or query param)."""
    if not ADMIN_SECRET:
        return False  # fail closed: no secret configured means no admin access, ever
    supplied = req.headers.get("X-Admin-Secret") or req.args.get("admin_secret") or ""
    return secrets.compare_digest(supplied, ADMIN_SECRET)


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


@app.route("/v1/codes/generate", methods=["OPTIONS"])
@app.route("/v1/codes/claim", methods=["OPTIONS"])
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
            claimed_at TEXT,
            trial_started_at TEXT,
            activated_at TEXT,
            stripe_subscription_id TEXT,
            stripe_customer_id TEXT,
            months_paid INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'not_claimed',
            UNIQUE(store_domain, order_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_stripe_events (
            event_id TEXT PRIMARY KEY,
            processed_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS store_access_tokens (
            store_domain TEXT PRIMARY KEY,
            token TEXT NOT NULL UNIQUE,
            commission_rate REAL NOT NULL DEFAULT 2.50,
            created_at TEXT NOT NULL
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


def now_iso():
    return datetime.now(timezone.utc).isoformat()


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "time": now_iso()})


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
        (code, store_domain, order_id, now_iso()),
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
    if record["claimed_at"] is not None:
        return jsonify({"valid": False, "reason": "already_used"})
    return jsonify({"valid": True})


@app.route("/v1/codes/claim", methods=["POST"])
def claim_code():
    data = request.get_json(force=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "code is required"}), 400

    conn = get_db()
    record = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()
    if not record:
        conn.close()
        return jsonify({"error": "code not found"}), 404
    if record["claimed_at"] is not None:
        conn.close()
        return jsonify({"error": "code already claimed"}), 409

    conn.execute(
        "UPDATE codes SET claimed_at = ?, status = 'claimed' WHERE code = ?",
        (now_iso(), code),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "claimed"})


@app.route("/v1/webhooks/stripe", methods=["POST"])
def stripe_webhook():
    payload = request.get_data()
    sig_header = request.headers.get("Stripe-Signature", "")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.error.SignatureVerificationError):
        return jsonify({"error": "invalid signature"}), 400

    event_id = event.get("id")
    event_type = event.get("type")
    data_object = event.get("data", {}).get("object", {})

    conn = get_db()

    # Idempotency: Stripe can resend the same event. Skip if already handled.
    already = conn.execute(
        "SELECT 1 FROM processed_stripe_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if already:
        conn.close()
        return jsonify({"status": "already_processed"}), 200

    if event_type == "checkout.session.completed":
        code = (data_object.get("metadata") or {}).get("code")
        subscription_id = data_object.get("subscription")
        customer_id = data_object.get("customer")
        if code:
            code = code.strip().upper()
            record = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()
            if record:
                conn.execute(
                    """UPDATE codes
                       SET trial_started_at = ?, stripe_subscription_id = ?,
                           stripe_customer_id = ?, status = 'trial_started'
                       WHERE code = ? AND trial_started_at IS NULL""",
                    (now_iso(), subscription_id, customer_id, code),
                )

    elif event_type == "invoice.payment_succeeded":
        subscription_id = data_object.get("subscription")
        amount_paid = data_object.get("amount_paid", 0)
        # amount_paid == 0 means this was the $0 trial-start invoice, not a real charge.
        if subscription_id and amount_paid and amount_paid > 0:
            record = conn.execute(
                "SELECT * FROM codes WHERE stripe_subscription_id = ?", (subscription_id,)
            ).fetchone()
            if record:
                new_months = record["months_paid"] + 1
                if record["activated_at"] is None:
                    conn.execute(
                        """UPDATE codes
                           SET activated_at = ?, months_paid = ?, status = 'active_payer'
                           WHERE code = ?""",
                        (now_iso(), new_months, record["code"]),
                    )
                else:
                    conn.execute(
                        "UPDATE codes SET months_paid = ? WHERE code = ?",
                        (new_months, record["code"]),
                    )

    conn.execute(
        "INSERT INTO processed_stripe_events (event_id, processed_at) VALUES (?, ?)",
        (event_id, now_iso()),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"}), 200


def build_report_rows(store_domain, commission_rate):
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM codes WHERE store_domain = ?", (store_domain,)
    ).fetchall()
    conn.close()

    report_rows = []
    total = 0.0
    for r in rows:
        billable_months = min(r["months_paid"], COMMISSION_MONTH_CAP)
        commission_due = round(billable_months * commission_rate, 2)
        total += commission_due
        report_rows.append({
            "code": r["code"],
            "order_id": r["order_id"],
            "status": r["status"],
            "claimed_at": r["claimed_at"],
            "trial_started_at": r["trial_started_at"],
            "activated_at": r["activated_at"],
            "months_paid": r["months_paid"],
            "billable_months": billable_months,
            "commission_due": commission_due,
        })
    return report_rows, round(total, 2)


@app.route("/v1/reports/<store_domain>", methods=["GET"])
def monthly_report(store_domain):
    # Internal/admin use only — raw JSON, commission rate can be overridden for testing.
    if not check_admin(request):
        return jsonify({"error": "unauthorized"}), 403
    commission_rate = float(request.args.get("commission", 2.50))
    report_rows, total = build_report_rows(store_domain, commission_rate)
    return jsonify({
        "store_domain": store_domain,
        "commission_rate": commission_rate,
        "commission_month_cap": COMMISSION_MONTH_CAP,
        "rows": report_rows,
        "total_commission_due": total,
    })


@app.route("/v1/admin/stores/token", methods=["POST"])
def mint_store_token():
    # Tristan calls this once per partner to create (or rotate) their dashboard link.
    if not check_admin(request):
        return jsonify({"error": "unauthorized"}), 403

    data = request.get_json(force=True) or {}
    store_domain = (data.get("store_domain") or "").strip()
    commission_rate = float(data.get("commission_rate", 2.50))
    if not store_domain:
        return jsonify({"error": "store_domain is required"}), 400

    token = secrets.token_urlsafe(24)
    conn = get_db()
    conn.execute(
        """INSERT INTO store_access_tokens (store_domain, token, commission_rate, created_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(store_domain) DO UPDATE SET
             token = excluded.token,
             commission_rate = excluded.commission_rate""",
        (store_domain, token, commission_rate, now_iso()),
    )
    conn.commit()
    conn.close()

    dashboard_url = f"{request.host_url.rstrip('/')}/v1/dashboard/{store_domain}?token={token}"
    return jsonify({
        "store_domain": store_domain,
        "commission_rate": commission_rate,
        "token": token,
        "dashboard_url": dashboard_url,
    })


DASHBOARD_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Commission Report — {store}</title>
<style>
  body {{ font-family: -apple-system, Segoe UI, sans-serif; background: #0f1115; color: #e6e6e6;
         margin: 0; padding: 24px; }}
  h1 {{ font-size: 20px; margin-bottom: 4px; }}
  .meta {{ color: #9aa0a6; font-size: 13px; margin-bottom: 20px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid #2a2d33; }}
  th {{ color: #9aa0a6; font-weight: 600; font-size: 12px; text-transform: uppercase; }}
  .status-active_payer {{ color: #4ade80; }}
  .status-trial_started {{ color: #facc15; }}
  .status-claimed {{ color: #9aa0a6; }}
  .status-not_claimed {{ color: #6b7280; }}
  .total-row {{ font-weight: 700; font-size: 16px; margin-top: 20px; text-align: right; }}
  .empty {{ color: #9aa0a6; padding: 20px 0; }}
</style>
</head>
<body>
  <h1>Commission Report</h1>
  <div class="meta">{store} &middot; generated {generated_at} &middot; ${rate} per billable month, capped at {cap} months/customer</div>
  {table_html}
  <div class="total-row">Total commission due: ${total}</div>
</body>
</html>"""


@app.route("/v1/dashboard/<store_domain>", methods=["GET"])
def partner_dashboard(store_domain):
    token = request.args.get("token", "")
    conn = get_db()
    record = conn.execute(
        "SELECT * FROM store_access_tokens WHERE store_domain = ?", (store_domain,)
    ).fetchone()
    conn.close()

    if not record or not secrets.compare_digest(token, record["token"]):
        return Response("Not found or invalid link.", status=404, mimetype="text/plain")

    commission_rate = record["commission_rate"]
    rows, total = build_report_rows(store_domain, commission_rate)

    if not rows:
        table_html = '<div class="empty">No referred customers yet.</div>'
    else:
        body_rows = ""
        for r in rows:
            status_class = f"status-{r['status']}"
            body_rows += f"""<tr>
                <td>{escape(r['code'])}</td>
                <td class="{status_class}">{escape(r['status'])}</td>
                <td>{escape(r['claimed_at'] or '—')}</td>
                <td>{escape(r['trial_started_at'] or '—')}</td>
                <td>{escape(r['activated_at'] or '—')}</td>
                <td>{r['months_paid']}</td>
                <td>${r['commission_due']:.2f}</td>
            </tr>"""
        table_html = f"""<table>
            <tr>
                <th>Code</th><th>Status</th><th>Claimed</th><th>Trial Started</th>
                <th>First Payment</th><th>Months Paid</th><th>Commission Due</th>
            </tr>
            {body_rows}
        </table>"""

    html = DASHBOARD_TEMPLATE.format(
        store=escape(store_domain),
        generated_at=now_iso(),
        rate=f"{commission_rate:.2f}",
        cap=COMMISSION_MONTH_CAP,
        table_html=table_html,
        total=f"{total:.2f}",
    )
    return Response(html, mimetype="text/html")


@app.route("/v1/admin/codes/simulate-payment", methods=["POST"])
def simulate_payment():
    # TEST-ONLY UTILITY. Lets Tristan populate the dashboard with fake data to verify
    # it renders correctly, without needing a real Stripe webhook. Admin-secret protected.
    if not check_admin(request):
        return jsonify({"error": "unauthorized"}), 403

    data = request.get_json(force=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "code is required"}), 400

    conn = get_db()
    record = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()
    if not record:
        conn.close()
        return jsonify({"error": "code not found"}), 404

    fake_subscription_id = record["stripe_subscription_id"] or f"sub_test_{code}"
    new_months = record["months_paid"] + 1

    if record["trial_started_at"] is None:
        conn.execute(
            """UPDATE codes SET trial_started_at = ?, stripe_subscription_id = ?,
               stripe_customer_id = ?, status = 'trial_started' WHERE code = ?""",
            (now_iso(), fake_subscription_id, "cus_test", code),
        )

    if record["activated_at"] is None:
        conn.execute(
            """UPDATE codes SET activated_at = ?, months_paid = ?, status = 'active_payer'
               WHERE code = ?""",
            (now_iso(), new_months, code),
        )
    else:
        conn.execute("UPDATE codes SET months_paid = ? WHERE code = ?", (new_months, code))

    conn.commit()
    conn.close()
    return jsonify({"status": "simulated", "code": code, "months_paid": new_months})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
