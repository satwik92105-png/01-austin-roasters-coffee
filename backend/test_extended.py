import sys
import os
import json
import time
import hmac
import hashlib
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi.testclient import TestClient
from main import app, startup_populate
from auth import clear_all_lockouts

startup_populate()
clear_all_lockouts()

client = TestClient(app)

print("--- TESTING EXTENDED BACKEND CAPABILITIES (HARDENED RBAC & PAYMENT INTEGRITY) ---")

# 0. Authenticate admin
login_res = client.post("/api/auth/login", json={
    "email": "admin@flattrackcoffee.com",
    "password": "roastmaster123"
})
assert login_res.status_code == 200
admin_token = login_res.json()["access_token"]
admin_headers = {"Authorization": f"Bearer {admin_token}"}

# 1. Test authenticated menu create
item_payload = {
    "name": "Auth Verified Pour-Over",
    "category": "pourover",
    "price": 6.25,
    "description": "Created with JWT Bearer Token",
    "inStock": True
}
res = client.post("/api/menu", json=item_payload, headers=admin_headers)
assert res.status_code == 200, f"Failed create with Auth: {res.status_code} {res.text}"
created_item = res.json()
item_id = created_item["id"]
print("[PASS]: Menu item created with JWT Bearer Token")

# 2. Test authenticated menu update (both path and body)
update_payload = {
    "name": "Auth Verified Pour-Over Updated",
    "category": "pourover",
    "price": 6.75,
    "description": "Updated price",
    "inStock": False
}
res_put = client.put(f"/api/menu/{item_id}", json=update_payload, headers=admin_headers)
assert res_put.status_code == 200
assert res_put.json()["price"] == 6.75
print("[PASS]: Menu item updated via PUT /api/menu/{id}")

# 3. Test authenticated stock toggle
res_stock = client.patch(f"/api/menu/{item_id}/stock", headers=admin_headers)
assert res_stock.status_code == 200
assert res_stock.json()["inStock"] == True
print("[PASS]: Menu item stock toggled via PATCH /api/menu/{id}/stock")

# 4. Test delete
res_del = client.delete(f"/api/menu/{item_id}", headers=admin_headers)
assert res_del.status_code == 200
print("[PASS]: Menu item deleted with JWT Bearer Token")

# 5. Test client cannot forge paidOnline=True (422) and valid online checkout initializes UNPAID
tampered_payload = {
    "customerName": "Elena Rostova",
    "phone": "(512) 555-8888",
    "email": "elena@example.com",
    "items": [
        {"id": 1, "name": "Dogspeed Espresso Double", "price": 4.50, "qty": 2, "customizations": "Oat Milk"}
    ],
    "subtotal": 9.00,
    "notes": "Fast please",
    "paidOnline": True
}
res_forged = client.post("/api/orders", json=tampered_payload)
assert res_forged.status_code == 422, f"Expected 422 on client paidOnline attempt, got {res_forged.status_code}"
print("[PASS]: Forged client paidOnline=True rejected with 422 Unprocessable Entity")

order_payload = {
    "customerName": "Elena Rostova",
    "phone": "(512) 555-8888",
    "email": "elena@example.com",
    "items": [
        {"id": 1, "name": "Dogspeed Espresso Double", "price": 4.50, "qty": 2, "customizations": "Oat Milk"}
    ],
    "subtotal": 9.00,
    "notes": "Fast please",
    "checkoutMethod": "online"
}
res_ord = client.post("/api/orders", json=order_payload)
assert res_ord.status_code == 200, f"Order failed: {res_ord.status_code} {res_ord.text}"
ord_data = res_ord.json()
assert ord_data["paidOnline"] is False
assert ord_data["paymentStatus"] == "UNPAID"
print("[PASS]: Online checkout order initialized server-side as UNPAID")

# 6. Test simulated checkout session labels itself is_simulated: True
sim_res = client.post("/api/checkout/create-session", json={"orderId": ord_data["id"]})
assert sim_res.status_code == 200
assert sim_res.json().get("is_simulated") is True
assert sim_res.json().get("paymentStatus") == "UNPAID"
print("[PASS]: Test-mode checkout session labeled is_simulated=True and UNPAID")

# 7. Test Stripe webhook transition to PAID with HMAC signature
old_wh = os.environ.get("STRIPE_WEBHOOK_SECRET")
test_wh_secret = "whsec_extended_test_2026"
os.environ["STRIPE_WEBHOOK_SECRET"] = test_wh_secret
try:
    ev_bytes = json.dumps({
        "id": f"evt_ext_{uuid.uuid4().hex[:10]}",
        "type": "checkout.session.completed",
        "data": {"object": {"metadata": {"order_id": ord_data["id"]}, "payment_status": "paid"}}
    }).encode("utf-8")
    ts = int(time.time())
    sig = hmac.new(test_wh_secret.encode("utf-8"), f"{ts}.".encode("utf-8") + ev_bytes, hashlib.sha256).hexdigest()
    wh_res = client.post("/api/webhooks/stripe", content=ev_bytes, headers={"Stripe-Signature": f"t={ts},v1={sig}"})
    assert wh_res.status_code == 200
finally:
    if old_wh is None:
        os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
    else:
        os.environ["STRIPE_WEBHOOK_SECRET"] = old_wh

# 8. Test GET /api/orders has the order marked PAID after verified webhook
res_all_orders = client.get("/api/orders", headers=admin_headers)
assert res_all_orders.status_code == 200
matching = [o for o in res_all_orders.json() if o["id"] == ord_data["id"]]
assert len(matching) == 1
assert matching[0]["paidOnline"] is True
assert matching[0]["paymentStatus"] == "PAID"
assert matching[0]["customerPhone"] == "(512) 555-8888"
print("[PASS]: Verified Stripe webhook transitioned order to PAID in GET /api/orders")

print("\nALL EXTENDED VERIFICATIONS PASSED 100%!")
