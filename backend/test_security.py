import os
import json
import time
import hmac
import hashlib
import pytest
from fastapi.testclient import TestClient
from main import app, startup_populate
from auth import clear_all_lockouts, resolve_secret_key
from database import SessionLocal
from models import LoginAttemptModel, RateLimitRecordModel

# Ensure database is seeded for tests
startup_populate()

client = TestClient(app)

def setup_function():
    # Clear persistent lockout and rate limit records before each test to ensure test isolation
    clear_all_lockouts()

def test_health_check():
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert res.json()["service"] == "Flat Track Coffee Roasters Enterprise API"
    # Verify security headers injected
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("x-frame-options") == "SAMEORIGIN"
    assert "default-src" in res.headers.get("content-security-policy", "")

def test_public_can_read_menu():
    res = client.get("/api/menu")
    assert res.status_code == 200
    items = res.json()
    assert isinstance(items, list)
    assert len(items) > 0
    # Must not expose internal soft-delete flags or deleted items
    for item in items:
        assert "name" in item
        assert "price" in item

def test_unauthenticated_cannot_mutate_menu():
    payload = {
        "name": "Malicious Fake Espresso",
        "category": "espresso",
        "price": 0.01,
        "description": "Unauthorized injection attempt",
        "in_stock": True,
        "customizable": False
    }
    # 1. Unauthenticated Create -> 401 or 403
    res = client.post("/api/menu", json=payload)
    assert res.status_code in [401, 403]

    # 2. Unauthenticated Delete -> 401 or 403
    res = client.delete("/api/menu/1")
    assert res.status_code in [401, 403]

    # 3. Unauthenticated Toggle Stock -> 401 or 403
    res = client.patch("/api/menu/1/stock?in_stock=false")
    assert res.status_code in [401, 403]

def test_admin_login_and_authenticated_mutation():
    # 1. Login with owner credentials
    login_res = client.post("/api/auth/login", json={
        "email": "admin@flattrackcoffee.com",
        "password": "roastmaster123"
    })
    assert login_res.status_code == 200
    data = login_res.json()
    token = data["access_token"]
    assert token is not None
    assert data["role"] == "admin"

    headers = {"Authorization": f"Bearer {token}"}

    # 2. Add product as authenticated admin
    create_res = client.post("/api/menu", json={
        "name": "Austin Cold Brew Nitro Float",
        "category": "cold",
        "price": 7.50,
        "description": "Nitro cold brew with vanilla bean gelato",
        "badge": "Staff Favorite",
        "in_stock": True,
        "customizable": False
    }, headers=headers)
    assert create_res.status_code == 200
    new_item = create_res.json()
    new_id = new_item["id"]

    # 3. Soft-delete item as admin
    del_res = client.delete(f"/api/menu/{new_id}", headers=headers)
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True

    # 4. Verify soft-deleted item is excluded from public menu
    menu_res = client.get("/api/menu")
    assert menu_res.status_code == 200
    active_ids = [i["id"] for i in menu_res.json()]
    assert new_id not in active_ids

def test_brute_force_lockout_429():
    bad_payload = {
        "email": "admin@flattrackcoffee.com",
        "password": "wrong_password_attempt"
    }

    # First 4 attempts fail with 401 Unauthorized
    for i in range(4):
        res = client.post("/api/auth/login", json=bad_payload)
        assert res.status_code == 401, f"Attempt {i+1} should fail with 401"

    # 5th attempt triggers lockout -> 429 Too Many Requests
    lockout_res = client.post("/api/auth/login", json=bad_payload)
    assert lockout_res.status_code == 429
    assert "Retry-After" in lockout_res.headers
    assert lockout_res.headers["Retry-After"] == "900"

def test_mass_assignment_and_server_side_total_recalculation():
    # Client attempts to pass fraudulent subtotal = 0.01 and total = 0.01
    # Catalog price for 'Dogspeed Espresso Double' is $4.50
    tampered_payload = {
        "customerName": "Savvy Attacker",
        "phone": "(512) 555-0199",
        "items": [
            {
                "name": "Dogspeed Espresso Double",
                "qty": 2,
                "price": 0.01  # Fraudulent price attempt
            }
        ],
        "subtotal": 0.02,     # Fraudulent subtotal attempt
        "notes": "Fast please",
        "checkoutMethod": "counter"
    }

    res = client.post("/api/orders", json=tampered_payload)
    assert res.status_code == 200
    order = res.json()

    # Server must have calculated subtotal based on DB ($4.50 * 2 = $9.00)
    assert order["subtotal"] == 9.00
    assert order["tax"] == 0.74   # 9.00 * 0.0825 = 0.7425 -> 0.74
    assert order["total"] == 9.74  # 9.00 + 0.74 = 9.74

def test_xss_input_sanitization():
    xss_payload = {
        "customerName": "Test <script>alert('xss')</script> User",
        "phone": "(512) 555-0123",
        "items": [
            {
                "name": "Flat Track Classic Cortado",
                "qty": 1,
                "price": 5.00,
                "customizations": "<b>Extra hot</b>"
            }
        ],
        "notes": "<img src=x onerror=alert(1)> Urgent pickup",
        "checkoutMethod": "counter"
    }

    res = client.post("/api/orders", json=xss_payload)
    assert res.status_code == 200
    order = res.json()

    # Raw <script> and <img> must be HTML-escaped
    assert "<script>" not in order["customerName"]
    assert "&lt;script&gt;" in order["customerName"]
    assert "<img" not in order["notes"]
    assert "&lt;img" in order["notes"]

import uuid

def test_idempotency_key_duplicate_prevention():
    idempotency_key = f"unique-uuid-key-austin-test-{uuid.uuid4()}"
    headers = {"Idempotency-Key": idempotency_key}

    payload = {
        "customerName": "Alice Idempotent",
        "phone": "(512) 555-0144",
        "items": [
            {
                "name": "Flat Track Classic Cortado",
                "qty": 1,
                "price": 5.00
            }
        ],
        "notes": "Testing idempotency",
        "checkoutMethod": "online"
    }

    # First request creates order
    res1 = client.post("/api/orders", json=payload, headers=headers)
    assert res1.status_code == 200
    order1 = res1.json()

    # Second request with SAME Idempotency-Key returns cached order without creating a new one
    res2 = client.post("/api/orders", json=payload, headers=headers)
    assert res2.status_code == 200
    order2 = res2.json()

    # Both must match the same order ID and total
    assert order1["id"] == order2["id"]
    assert order1["total"] == order2["total"]

def get_admin_token() -> str:
    login_res = client.post("/api/auth/login", json={
        "email": "admin@flattrackcoffee.com",
        "password": "roastmaster123"
    })
    return login_res.json()["access_token"]

def test_kds_role_authorization():
    # 1. Unauthenticated status update should fail
    fail_res = client.patch("/api/orders/FT-1234/status?new_status=Brewing")
    assert fail_res.status_code in [401, 403]

    # 2. Admin PIN bypass is rejected
    pin_res = client.patch("/api/orders/FT-1234/status?new_status=Brewing", headers={"X-Admin-PIN": "1234"})
    assert pin_res.status_code in [401, 403]

    # First create an order
    order_res = client.post("/api/orders", json={
        "customerName": "KDS Tester",
        "phone": "(512) 555-0123",
        "items": [{"name": "Flat Track Classic Cortado", "qty": 1, "price": 5.00}]
    })
    order_id = order_res.json()["id"]

    # 3. Advance status using valid JWT Bearer token
    token = get_admin_token()
    succ_res = client.patch(
        f"/api/orders/{order_id}/status?new_status=Brewing",
        headers={"Authorization": f"Bearer {token}"}
    )
    assert succ_res.status_code == 200
    assert succ_res.json()["status"] == "Brewing"

def test_audit_logging_and_pagination():
    # 1. Non-admin cannot read audit logs
    unauth_res = client.get("/api/audit-logs")
    assert unauth_res.status_code in [401, 403]

    # 2. Admin can read audit logs with valid JWT Bearer token
    token = get_admin_token()
    admin_headers = {"Authorization": f"Bearer {token}"}
    logs_res = client.get("/api/audit-logs?page=1&limit=10", headers=admin_headers)
    assert logs_res.status_code == 200
    logs = logs_res.json()
    assert isinstance(logs, list)
    assert len(logs) > 0
    # Check structure
    first_log = logs[0]
    assert "action" in first_log
    assert "actor" in first_log
    assert "timestamp_utc" in first_log

def test_menu_upsert_and_id_normalization():
    token = get_admin_token()
    admin_headers = {"Authorization": f"Bearer {token}"}
    
    # 1. Update item #9 using prefixed 'm9' ID
    res = client.put("/api/menu/m9", json={
        "name": "Dogspeed Blend Whole Bean (12oz)",
        "category": "beans",
        "price": 20.50,
        "description": "Updated via m9 prefix",
        "in_stock": True,
        "customizable": True
    }, headers=admin_headers)
    assert res.status_code == 200
    data = res.json()
    assert data["id"] == 9
    assert data["price"] == 20.50

    # 2. Update item #10 using PATCH and string '10'
    res_patch = client.patch("/api/menu/10", json={
        "name": "Mexico Oaxaca Pluma Whole Bean (12oz)",
        "category": "beans",
        "price": 22.50,
        "description": "Updated via PATCH",
        "in_stock": True,
        "customizable": True
    }, headers=admin_headers)
    assert res_patch.status_code == 200
    assert res_patch.json()["id"] == 10
    assert res_patch.json()["price"] == 22.50

    # 3. Verify public menu returns 10 items sorted in order
    menu_res = client.get("/api/menu")
    assert menu_res.status_code == 200
    menu = menu_res.json()
    assert len(menu) >= 10
    ids = [item["id"] for item in menu[:10]]
    assert ids == list(range(1, 11))

def test_pin_bypass_is_completely_rejected():
    res = client.get("/api/orders", headers={"X-Admin-PIN": "1234"})
    assert res.status_code == 401
    
    res_param = client.get("/api/orders?pin=1234")
    assert res_param.status_code == 401

def test_unauthenticated_cannot_access_orders_or_reservations_pii():
    assert client.get("/api/orders").status_code == 401
    assert client.get("/api/reservations").status_code == 401
    assert client.get("/api/inquiries").status_code == 401
    assert client.get("/api/subscribers").status_code == 401

def test_customer_order_tracking_masks_pii():
    # Create order
    order_res = client.post("/api/orders", json={
        "customerName": "Jane Austin",
        "phone": "(512) 555-8888",
        "items": [{"name": "Flat Track Classic Cortado", "qty": 1, "price": 5.00}]
    })
    assert order_res.status_code == 200
    order_id = order_res.json()["id"]

    # Unauthenticated lookup (customer tracking)
    track_res = client.get(f"/api/orders/{order_id}")
    assert track_res.status_code == 200
    track_data = track_res.json()
    assert track_data["customerName"] == "J***"
    assert "phone" not in track_data
    assert "customerPhone" not in track_data

    # Authenticated staff lookup gets full details
    token = get_admin_token()
    staff_res = client.get(f"/api/orders/{order_id}", headers={"Authorization": f"Bearer {token}"})
    assert staff_res.status_code == 200
    staff_data = staff_res.json()
    assert staff_data["customerName"] == "Jane Austin"
    assert staff_data["phone"] == "(512) 555-8888"

def test_order_modifier_and_stock_validation():
    token = get_admin_token()
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Test out-of-stock item rejects order
    client.patch("/api/menu/1/stock?in_stock=false", headers=headers)
    fail_res = client.post("/api/orders", json={
        "customerName": "Stock Tester",
        "phone": "(512) 555-0123",
        "items": [{"id": 1, "name": "Dogspeed Espresso Double", "qty": 1, "price": 4.50}]
    })
    assert fail_res.status_code == 400
    assert "out of stock" in fail_res.json()["detail"].lower()
    
    # Restore stock
    client.patch("/api/menu/1/stock?in_stock=true", headers=headers)

    # 2. Test server-side modifier valuation (+0.75 for Oat Milk)
    mod_res = client.post("/api/orders", json={
        "customerName": "Modifier Tester",
        "phone": "(512) 555-0123",
        "items": [{
            "id": 2,
            "name": "Flat Track Classic Cortado",
            "qty": 1,
            "price": 5.00,
            "customizations": "Oat Milk (+$0.75)"
        }]
    })
    assert mod_res.status_code == 200
    mod_order = mod_res.json()
    # Cortado base $5.00 + $0.75 Oat Milk = $5.75
    assert mod_order["subtotal"] == 5.75
    assert mod_order["tax"] == 0.47
    assert mod_order["total"] == 6.22

def test_resend_notification_endpoint():
    # With valid staff JWT and no RESEND_API_KEY, must honestly report 503 / delivered: False
    token = get_admin_token()
    old_key = os.environ.pop("RESEND_API_KEY", None)
    try:
        res = client.post(
            "/api/notifications/send-confirmation",
            json={
                "email": "customer@example.com",
                "subject": "Table Reservation Confirmed",
                "details": {"Booking Ref": "#RES-101", "Party": "2 Guests"}
            },
            headers={"Authorization": f"Bearer {token}"}
        )
        assert res.status_code == 503
        assert res.json().get("delivered") is False
    finally:
        if old_key is not None:
            os.environ["RESEND_API_KEY"] = old_key


def test_production_requires_persistent_secret_key():
    old_env = os.environ.get("ENV")
    old_vercel = os.environ.get("VERCEL")
    old_secret = os.environ.get("SECRET_KEY")
    try:
        os.environ["ENV"] = "production"
        os.environ.pop("SECRET_KEY", None)
        raised_missing = False
        try:
            resolve_secret_key()
        except RuntimeError:
            raised_missing = True
        assert raised_missing, "Production must fail startup when SECRET_KEY is missing"

        os.environ["SECRET_KEY"] = "too-short-secret"
        raised_weak = False
        try:
            resolve_secret_key()
        except RuntimeError:
            raised_weak = True
        assert raised_weak, "Production must fail startup when SECRET_KEY < 32 chars"

        os.environ["SECRET_KEY"] = "a" * 64
        assert resolve_secret_key() == "a" * 64
    finally:
        if old_env is None: os.environ.pop("ENV", None)
        else: os.environ["ENV"] = old_env
        if old_vercel is None: os.environ.pop("VERCEL", None)
        else: os.environ["VERCEL"] = old_vercel
        if old_secret is None: os.environ.pop("SECRET_KEY", None)
        else: os.environ["SECRET_KEY"] = old_secret


def test_revoked_jwt_cannot_be_reused():
    token = get_admin_token()
    headers = {"Authorization": f"Bearer {token}"}

    # Valid before logout
    assert client.get("/api/orders", headers=headers).status_code == 200

    # Logout revokes JTI
    logout_res = client.post("/api/auth/logout", headers=headers)
    assert logout_res.status_code == 200
    assert logout_res.json().get("logged_out") is True

    # Reusing revoked token returns 401
    reused_res = client.get("/api/orders", headers=headers)
    assert reused_res.status_code == 401
    assert "revoked" in reused_res.json().get("detail", "").lower()


def test_lockout_persists_across_restart_and_spoofed_xff():
    target_email = "admin@flattrackcoffee.com"
    # 5 failed logins rotating spoofed X-Forwarded-For headers
    for i in range(4):
        r = client.post(
            "/api/auth/login",
            json={"email": target_email, "password": "wrong-password"},
            headers={"X-Forwarded-For": f"10.0.0.{i + 1}"}
        )
        assert r.status_code == 401

    r5 = client.post(
        "/api/auth/login",
        json={"email": target_email, "password": "wrong-password"},
        headers={"X-Forwarded-For": "10.0.0.99"}
    )
    assert r5.status_code == 429
    assert r5.headers.get("Retry-After") == "900"

    # Simulate restart / new TestClient instance + different spoofed XFF header
    fresh_client = TestClient(app)
    r6 = fresh_client.post(
        "/api/auth/login",
        json={"email": target_email, "password": "roastmaster123"},
        headers={"X-Forwarded-For": "198.51.100.250"}
    )
    assert r6.status_code == 429

    # Verify legitimate user regains access once lockout window expires
    db = SessionLocal()
    try:
        for rec in db.query(LoginAttemptModel).all():
            rec.locked_until = time.time() - 5
        db.commit()
    finally:
        db.close()

    r_recovered = fresh_client.post(
        "/api/auth/login",
        json={"email": target_email, "password": "roastmaster123"}
    )
    assert r_recovered.status_code == 200
    assert "access_token" in r_recovered.json()


def test_client_cannot_forge_paid_online():
    # 1. Sending paidOnline, paid_online, or payment_status in POST /api/orders returns 422
    for forbidden_field in [{"paidOnline": True}, {"paid_online": True}, {"payment_status": "PAID"}]:
        payload = {
            "customerName": "Payment Attacker",
            "phone": "(512) 555-9999",
            "items": [{"name": "Flat Track Classic Cortado", "qty": 1, "price": 5.00}],
            **forbidden_field
        }
        res = client.post("/api/orders", json=payload)
        assert res.status_code == 422, f"Expected 422 for {forbidden_field}, got {res.status_code}"

    # 2. Valid online order initializes strictly as UNPAID
    online_res = client.post("/api/orders", json={
        "customerName": "Online Buyer",
        "phone": "(512) 555-1212",
        "items": [{"name": "Flat Track Classic Cortado", "qty": 1, "price": 5.00}],
        "checkoutMethod": "online"
    })
    assert online_res.status_code == 200
    online_order = online_res.json()
    assert online_order["paymentStatus"] == "UNPAID"
    assert online_order["paidOnline"] is False
    assert online_order["status"] == "Awaiting Payment"

    # 3. Valid counter order initializes strictly as PAY_AT_COUNTER
    counter_res = client.post("/api/orders", json={
        "customerName": "Counter Buyer",
        "phone": "(512) 555-1313",
        "items": [{"name": "Flat Track Classic Cortado", "qty": 1, "price": 5.00}],
        "checkoutMethod": "counter"
    })
    assert counter_res.status_code == 200
    assert counter_res.json()["paymentStatus"] == "PAY_AT_COUNTER"
    assert counter_res.json()["paidOnline"] is False


def test_stripe_webhook_rejects_invalid_signature():
    # Create an UNPAID online order first
    ord_res = client.post("/api/orders", json={
        "customerName": "Stripe Buyer",
        "phone": "(512) 555-3434",
        "items": [{"name": "Flat Track Classic Cortado", "qty": 1, "price": 5.00}],
        "checkoutMethod": "online"
    })
    order_id = ord_res.json()["id"]

    old_wh_secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
    test_secret = "whsec_test_flattrack_signature_secret_2026"
    os.environ["STRIPE_WEBHOOK_SECRET"] = test_secret
    try:
        event_id = f"evt_test_{uuid.uuid4().hex[:12]}"
        event_payload = json.dumps({
            "id": event_id,
            "type": "checkout.session.completed",
            "data": {"object": {"metadata": {"order_id": order_id}, "payment_status": "paid"}}
        }).encode("utf-8")

        # 1. Missing Stripe-Signature returns 400
        res_missing = client.post("/api/webhooks/stripe", content=event_payload)
        assert res_missing.status_code in (400, 401)
        assert client.get(f"/api/orders/{order_id}").json()["paymentStatus"] == "UNPAID"

        # 2. Invalid Stripe-Signature returns 400/401
        res_invalid = client.post(
            "/api/webhooks/stripe",
            content=event_payload,
            headers={"Stripe-Signature": f"t={int(time.time())},v1=deadbeef0000"}
        )
        assert res_invalid.status_code in (400, 401)
        assert client.get(f"/api/orders/{order_id}").json()["paymentStatus"] == "UNPAID"

        # 3. Valid HMAC-SHA256 Stripe signature transitions order to PAID and deduplicates replays
        ts = int(time.time())
        sig = hmac.new(
            test_secret.encode("utf-8"),
            f"{ts}.".encode("utf-8") + event_payload,
            hashlib.sha256
        ).hexdigest()
        valid_headers = {"Stripe-Signature": f"t={ts},v1={sig}"}

        res_ok = client.post("/api/webhooks/stripe", content=event_payload, headers=valid_headers)
        assert res_ok.status_code == 200
        assert res_ok.json()["deduplicated"] is False
        assert client.get(f"/api/orders/{order_id}").json()["paymentStatus"] == "PAID"

        # 4. Replay of same event.id is deduplicated
        res_replay = client.post("/api/webhooks/stripe", content=event_payload, headers=valid_headers)
        assert res_replay.status_code == 200
        assert res_replay.json()["deduplicated"] is True
    finally:
        if old_wh_secret is None:
            os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
        else:
            os.environ["STRIPE_WEBHOOK_SECRET"] = old_wh_secret


def test_email_endpoint_blocks_open_relay_and_honest_failure():
    # 1. Arbitrary recipient without auth or matching order/reservation is rejected (403)
    res_relay = client.post("/api/notifications/send-confirmation", json={
        "email": "arbitrary-victim@example.com",
        "subject": "Spam Relay Attempt",
        "details": {"Msg": "Phishing"}
    })
    assert res_relay.status_code in (403, 404)

    # 2. Email header injection (\r\n) is rejected with 422
    res_inj = client.post("/api/notifications/send-confirmation", json={
        "email": "victim@example.com\r\nBcc:evil@attacker.com",
        "subject": "Test",
        "details": {}
    })
    assert res_inj.status_code == 422

    # 3. Matching order reference + email passes authorization, and missing RESEND_API_KEY does NOT report delivered: true
    ord_res = client.post("/api/orders", json={
        "customerName": "Email Owner",
        "email": "owner.buyer@example.com",
        "phone": "(512) 555-7777",
        "items": [{"name": "Flat Track Classic Cortado", "qty": 1, "price": 5.00}],
        "checkoutMethod": "counter"
    })
    order_id = ord_res.json()["id"]

    old_key = os.environ.pop("RESEND_API_KEY", None)
    try:
        res_honest = client.post("/api/notifications/send-confirmation", json={
            "email": "owner.buyer@example.com",
            "referenceId": order_id,
            "subject": "Order Confirmation",
            "details": {"Order": order_id}
        })
        assert res_honest.status_code == 503
        assert res_honest.json().get("delivered") is False

        # Mismatched email for the same orderId must be rejected 403
        res_mismatch = client.post("/api/notifications/send-confirmation", json={
            "email": "wrong-person@example.com",
            "referenceId": order_id,
            "subject": "Order Confirmation",
            "details": {}
        })
        assert res_mismatch.status_code == 403
    finally:
        if old_key is not None:
            os.environ["RESEND_API_KEY"] = old_key


def test_cors_blocks_disallowed_origin():
    res_evil = client.options("/api/orders", headers={
        "Origin": "https://evil.example.com",
        "Access-Control-Request-Method": "POST"
    })
    assert res_evil.headers.get("access-control-allow-origin") is None

    res_evil_get = client.get("/api/menu", headers={"Origin": "https://evil.example.com"})
    assert res_evil_get.headers.get("access-control-allow-origin") is None

    res_allowed = client.options("/api/orders", headers={
        "Origin": "https://satwik92105-png.github.io",
        "Access-Control-Request-Method": "POST"
    })
    assert res_allowed.status_code == 200
    assert res_allowed.headers.get("access-control-allow-origin") == "https://satwik92105-png.github.io"
