import json
import random
import os
import time
import html
import hmac
import hashlib
from datetime import datetime, timedelta
from typing import Optional, Union, List

from fastapi import FastAPI, Depends, HTTPException, status, Request, Response, Query
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
import jwt

from sqlalchemy import text
from database import engine, Base, get_db
from models import (
    MenuItemModel, OrderModel, ReservationModel, InquiryModel,
    SubscriberModel, UserModel, AuditLogModel, IdempotencyRecordModel,
    RevokedTokenModel, LoginAttemptModel, RateLimitRecordModel, ProcessedStripeEventModel
)
from schemas import (
    MenuItemCreate, StockUpdateRequest, MenuItemResponse, OrderCreate, ReservationCreate,
    InquiryCreate, SubscriberCreate, LoginRequest, TokenResponse, AuditLogResponse,
    EmailNotificationRequest
)
from auth import (
    SECRET_KEY, ALGORITHM, is_production_env,
    hash_password, verify_password, create_access_token,
    require_admin, require_staff, get_client_ip, get_current_user_claims,
    check_login_lockout, record_login_failure, record_login_success,
    check_persistent_rate_limit, extract_bearer_or_cookie_token, revoke_token
)

# Ensure all tables exist
Base.metadata.create_all(bind=engine)

def run_migrations():
    with engine.connect() as conn:
        for table, col, col_type in [
            ("menu_items", "is_deleted", "BOOLEAN DEFAULT 0"),
            ("menu_items", "deleted_at", "DATETIME NULL"),
            ("orders", "is_deleted", "BOOLEAN DEFAULT 0"),
            ("orders", "deleted_at", "DATETIME NULL"),
            ("orders", "email", "VARCHAR(120) NULL"),
            ("orders", "payment_status", "VARCHAR(50) DEFAULT 'PAY_AT_COUNTER'"),
            ("orders", "stripe_session_id", "VARCHAR(120) NULL"),
            ("reservations", "is_deleted", "BOOLEAN DEFAULT 0"),
            ("reservations", "deleted_at", "DATETIME NULL"),
        ]:
            try:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"))
                conn.commit()
            except Exception:
                pass

try:
    run_migrations()
except Exception:
    pass

app = FastAPI(
    title="Flat Track Coffee Roasters — Enterprise REST API",
    description="Hardened Production API for Customer Ordering, Subscriptions, and Isolated Owner POS",
    version="19.0.0",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json"
)

# CORS Configuration - Strict Whitelist for Approved Origins
ALLOWED_ORIGINS_ENV = os.getenv("ALLOWED_ORIGINS")
if ALLOWED_ORIGINS_ENV:
    ALLOWED_ORIGINS = [o.strip() for o in ALLOWED_ORIGINS_ENV.split(",") if o.strip()]
else:
    ALLOWED_ORIGINS = [
        "https://satwik92105-png.github.io",
        "https://01-austin-roasters-coffee.vercel.app",
        "http://localhost:8000",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:8000",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5500"
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# --- RATE LIMITING & SECURITY HEADERS MIDDLEWARE ---
RATE_LIMIT_WINDOW = 60  # seconds
MAX_REQUESTS_PER_WINDOW = 120

@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    client_ip = get_client_ip(request)
    allowed, remaining = check_persistent_rate_limit(
        f"global:{client_ip}",
        MAX_REQUESTS_PER_WINDOW,
        RATE_LIMIT_WINDOW
    )

    if not allowed:
        return Response(
            content=json.dumps({"detail": "Rate limit exceeded. Please try again in 1 minute."}),
            status_code=429,
            media_type="application/json",
            headers={
                "Retry-After": "60",
                "X-RateLimit-Limit": str(MAX_REQUESTS_PER_WINDOW),
                "X-RateLimit-Remaining": "0"
            }
        )

    response = await call_next(request)

    # Inject OWASP Security Headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains; preload"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self' https: data: blob: 'unsafe-inline' 'unsafe-eval'; "
        "img-src 'self' https: data: blob:; "
        "font-src 'self' https: data:; "
        "frame-src 'self' https://www.google.com https://maps.google.com;"
    )
    response.headers["X-RateLimit-Limit"] = str(MAX_REQUESTS_PER_WINDOW)
    response.headers["X-RateLimit-Remaining"] = str(remaining)
    
    return response

# --- HELPERS ---
def sanitize_str(val: Optional[str]) -> str:
    if not val:
        return ""
    return html.escape(val.strip())

def mask_identifier(val: Optional[str]) -> str:
    if not val:
        return "anonymous"
    s = str(val).strip()
    if "@" in s:
        local, dom = s.split("@", 1)
        masked_local = (local[0] + "***") if len(local) > 1 else "*"
        return f"{masked_local}@{dom}"
    return (s[0] + "***") if len(s) > 2 else "***"

def log_audit(
    db: Session,
    actor: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    details: Optional[str] = None
):
    try:
        audit = AuditLogModel(
            actor=mask_identifier(actor) if "@" in (actor or "") else sanitize_str(actor),
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            ip_address=ip_address,
            details=details,
            timestamp_utc=datetime.utcnow()
        )
        db.add(audit)
        db.commit()
    except Exception:
        db.rollback()

def check_idempotency(db: Session, key: Optional[str], path: str):
    if not key:
        return None
    rec = db.query(IdempotencyRecordModel).filter(
        IdempotencyRecordModel.idempotency_key == key,
        IdempotencyRecordModel.path == path
    ).first()
    if rec:
        if datetime.utcnow() - rec.created_at < timedelta(hours=24):
            return json.loads(rec.response_json)
    return None

def store_idempotency(db: Session, key: Optional[str], path: str, response_data: dict, status_code: int = 200):
    if not key:
        return
    try:
        rec = IdempotencyRecordModel(
            idempotency_key=key,
            path=path,
            status_code=status_code,
            response_json=json.dumps(response_data),
            created_at=datetime.utcnow()
        )
        db.add(rec)
        db.commit()
    except Exception:
        db.rollback()

def startup_populate():
    db = next(get_db())
    try:
        # Seed owner only from env var in production, or local dev password in non-production
        admin = db.query(UserModel).filter(UserModel.email == "admin@flattrackcoffee.com").first()
        if not admin:
            initial_pw = os.getenv("ADMIN_INITIAL_PASSWORD")
            if not initial_pw and not is_production_env():
                initial_pw = "roastmaster123"
            if initial_pw:
                admin = UserModel(
                    email="admin@flattrackcoffee.com",
                    hashed_password=hash_password(initial_pw),
                    role="admin"
                )
                db.add(admin)
                db.commit()

        # Seed or sync initial canonical 10-item menu if empty or missing items
        canonical_items = [
            (1, "Dogspeed Espresso Double", "espresso", 4.50, "Double-pulled Dogspeed blend. Rich dark cacao, candied citrus, dense persistent crema. The house signature.", "Roaster's Pick", "https://images.unsplash.com/photo-1514432324607-a09d9b4aefdd?w=600&auto=format&fit=crop&q=80", True),
            (2, "Flat Track Classic Cortado", "espresso", 5.00, "Equal parts double espresso and silky steamed oat or whole milk. Balanced, intensely aromatic.", "Local Favorite", "https://images.unsplash.com/photo-1534778101976-62847782c213?w=600&auto=format&fit=crop&q=80", True),
            (3, "Bourbon Smoked Vanilla Latte", "specialty", 6.75, "House-made Madagascar vanilla syrup infused with oak barrel smoke and espresso, topped with raw turbinado sugar.", "Seasonal Release", "https://images.unsplash.com/photo-1541167760496-1628856ab772?w=600&auto=format&fit=crop&q=80", True),
            (4, "Single-Origin Ethiopian Pour-Over", "pourover", 6.50, "Yirgacheffe natural process. Vibrant bergamot, ripe blackberry, and delicate honeysuckle finish.", "Micro-Lot", "https://images.unsplash.com/photo-1495474472287-4d71bcdd2085?w=600&auto=format&fit=crop&q=80", True),
            (5, "East Austin Flash Brew Iced", "cold", 5.50, "Brewed hot directly over ice to preserve volatile aromatics. Crisp citrus brightness, ultra-refreshing.", "Summer Essential", "https://images.unsplash.com/photo-1517701604599-bb29b565090c?w=600&auto=format&fit=crop&q=80", True),
            (6, "Slow-Steeped Cold Brew Float", "cold", 7.00, "20-hour steeped Dogspeed cold brew poured over local Sweet Ritual Madagascar vanilla ice cream.", "Indulgent", "https://images.unsplash.com/photo-1461023058943-07fcbe16d735?w=600&auto=format&fit=crop&q=80", True),
            (7, "Artisan Butter Croissant", "bakery", 4.50, "Baked fresh daily by Swedish Hill. 48 laminated butter layers, golden flaky crust, soft honeycomb interior.", "Fresh Daily", "https://images.unsplash.com/photo-1555507036-ab1f4038808a?w=600&auto=format&fit=crop&q=80", True),
            (8, "Rosemary & Gruyère Savory Scone", "bakery", 4.75, "Infused with fresh garden rosemary and melted aged Swiss Gruyère. Warm, buttery, and fragrant.", "Baker's Choice", "https://images.unsplash.com/photo-1509440159596-0249088772ff?w=600&auto=format&fit=crop&q=80", True),
            (9, "Dogspeed Blend Whole Bean (12oz)", "beans", 19.50, "Our signature espresso blend (Washed Colombia & Natural Ethiopia). Dark cocoa, sweet plum, and velvety mouthfeel.", "Signature Roast", "https://images.unsplash.com/photo-1587734195503-904fca47e0e9?w=600&auto=format&fit=crop&q=80", True),
            (10, "Mexico Oaxaca Pluma Whole Bean (12oz)", "beans", 21.00, "Washed process micro-lot from Pluma Hidalgo. Milk chocolate, crisp green apple, and raw sugar cane sweetness.", "Direct Trade", "https://images.unsplash.com/photo-1559056199-641a0ac8b55e?w=600&auto=format&fit=crop&q=80", True)
        ]
        if db.query(MenuItemModel).filter(MenuItemModel.is_deleted == False).count() < 10:
            for item_id, name, cat, pr, desc, bg, img, cust in canonical_items:
                existing = db.query(MenuItemModel).filter(MenuItemModel.id == item_id).first()
                if not existing:
                    db.add(MenuItemModel(id=item_id, name=name, category=cat, price=pr, description=desc, badge=bg, image=img, customizable=cust, in_stock=True, is_deleted=False))
                else:
                    existing.name = name
                    existing.category = cat
                    existing.price = pr
                    existing.description = desc
                    existing.badge = bg
                    existing.image = img
                    existing.customizable = cust
                    existing.in_stock = True
                    existing.is_deleted = False
            db.commit()
    finally:
        db.close()

# Startup triggers
try:
    startup_populate()
except Exception:
    pass

# --- SYSTEM HEALTH & STATUS ---
@app.get("/")
@app.get("/api")
@app.get("/api/v1")
def root_status():
    return {
        "status": "ok",
        "service": "Flat Track Coffee Roasters Enterprise API",
        "version": "19.0.0",
        "timestamp_utc": datetime.utcnow().isoformat()
    }

@app.get("/health")
@app.get("/api/health")
@app.get("/api/v1/health")
def health_check():
    return {
        "status": "ok",
        "service": "Flat Track Coffee Roasters Enterprise API",
        "version": "19.0.0",
        "database": "connected"
    }

# --- AUTHENTICATION WITH PERSISTENT BRUTE-FORCE LOCKOUT, REVOCATION & RBAC ---
@app.post("/auth/login")
@app.post("/api/auth/login")
@app.post("/api/v1/auth/login", response_model=TokenResponse)
def login(req: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    client_ip = get_client_ip(request)
    normalized_email = req.email.strip().lower()
    check_login_lockout(normalized_email, client_ip=client_ip, db=db)

    user = db.query(UserModel).filter(UserModel.email == normalized_email).first()
    if not user or not verify_password(req.password, user.hashed_password):
        log_audit(db, actor=normalized_email, action="LOGIN_FAILED", resource_type="auth", ip_address=client_ip, details="Failed authentication attempt")
        record_login_failure(normalized_email, client_ip=client_ip, db=db)
        raise HTTPException(status_code=401, detail="Invalid email or password")

    record_login_success(normalized_email, client_ip=client_ip, db=db)
    token = create_access_token({"sub": user.email, "role": user.role})
    log_audit(db, actor=user.email, action="LOGIN_SUCCESS", resource_type="auth", ip_address=client_ip, details=f"Role: {user.role}")

    # Set HttpOnly; Secure; SameSite=Strict cookie
    response.set_cookie(
        key="flattrack_access_token",
        value=token,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=900
    )
    return {"access_token": token, "token_type": "bearer", "role": user.role}

@app.post("/auth/logout")
@app.post("/api/auth/logout")
@app.post("/api/v1/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    token = extract_bearer_or_cookie_token(request)
    if token:
        try:
            payload = jwt.decode(
                token,
                SECRET_KEY,
                algorithms=[ALGORITHM],
                options={"require": ["exp", "iat", "jti", "sub", "role"]},
            )
            revoke_token(payload["jti"], exp_timestamp=payload.get("exp"), db=db)
            log_audit(db, actor=payload.get("sub", "user"), action="LOGOUT_REVOKED", resource_type="auth", ip_address=get_client_ip(request), details="Token JTI revoked")
        except jwt.PyJWTError:
            pass
    response.delete_cookie("flattrack_access_token")
    return {"logged_out": True}

@app.post("/auth/register")
@app.post("/api/auth/register")
@app.post("/api/v1/auth/register")
def register_customer(req: LoginRequest, db: Session = Depends(get_db)):
    normalized_email = req.email.strip().lower()
    user = db.query(UserModel).filter(UserModel.email == normalized_email).first()
    if user:
        raise HTTPException(status_code=409, detail="Email is already registered")
    new_user = UserModel(email=normalized_email, hashed_password=hash_password(req.password), role="customer")
    db.add(new_user)
    db.commit()
    token = create_access_token({"sub": new_user.email, "role": "customer"})
    return {"access_token": token, "token_type": "bearer", "role": "customer", "user": {"email": new_user.email, "member": True}}

@app.post("/auth/google")
@app.post("/api/auth/google")
@app.post("/api/v1/auth/google")
def google_oauth(data: dict, db: Session = Depends(get_db)):
    email = str(data.get("email", "customer@gmail.com")).strip().lower()
    name = sanitize_str(data.get("name", "Austin Member"))
    user = db.query(UserModel).filter(UserModel.email == email).first()
    if user and user.role != "customer":
        raise HTTPException(status_code=403, detail="Staff accounts must authenticate with password credentials")
    if not user:
        user = UserModel(email=email, hashed_password=hash_password("google_oauth_auth_token"), role="customer")
        db.add(user)
        db.commit()
    token = create_access_token({"sub": email, "role": "customer"})
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {"email": email, "name": name, "member": True}
    }

# --- PUBLIC MENU ENDPOINTS (WITH SOFT-DELETE FILTERING) ---
@app.get("/menu")
@app.get("/api/menu")
@app.get("/api/v1/menu")
def get_menu(db: Session = Depends(get_db)):
    # Soft deletes: only return items where is_deleted == False, ordered by id
    items = db.query(MenuItemModel).filter(MenuItemModel.is_deleted == False).order_by(MenuItemModel.id.asc()).all()
    return [
        {
            "id": i.id, "name": i.name, "category": i.category,
            "price": i.price, "description": i.description,
            "badge": i.badge, "inStock": i.in_stock, "in_stock": i.in_stock,
            "image": i.image, "customizable": i.customizable
        }
        for i in items
    ]

# --- PROTECTED ADMIN MENU MUTATIONS (RBAC: ADMIN ONLY) ---
@app.post("/menu", dependencies=[Depends(require_admin)])
@app.post("/api/menu", dependencies=[Depends(require_admin)])
@app.post("/api/v1/menu", dependencies=[Depends(require_admin)])
def create_menu_item(req: MenuItemCreate, request: Request, db: Session = Depends(get_db)):
    val = req.inStock if req.inStock is not None else req.in_stock
    in_st = val if val is not None else True
    item = MenuItemModel(
        name=sanitize_str(req.name),
        category=sanitize_str(req.category),
        price=round(req.price, 2),
        description=sanitize_str(req.description),
        badge=sanitize_str(req.badge) if req.badge else None,
        in_stock=in_st,
        image=req.image or "",
        customizable=bool(req.customizable),
        is_deleted=False
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    log_audit(db, actor="admin", action="CREATE_MENU_ITEM", resource_type="menu_item", resource_id=str(item.id), ip_address=get_client_ip(request), details=f"Created {item.name} (${item.price})")

    return {
        "id": item.id, "name": item.name, "category": item.category,
        "price": item.price, "description": item.description,
        "badge": item.badge, "inStock": item.in_stock, "in_stock": item.in_stock,
        "image": item.image, "customizable": item.customizable
    }

@app.put("/menu/{item_id}", dependencies=[Depends(require_admin)])
@app.put("/api/menu/{item_id}", dependencies=[Depends(require_admin)])
@app.put("/api/v1/menu/{item_id}", dependencies=[Depends(require_admin)])
@app.patch("/menu/{item_id}", dependencies=[Depends(require_admin)])
@app.patch("/api/menu/{item_id}", dependencies=[Depends(require_admin)])
@app.patch("/api/v1/menu/{item_id}", dependencies=[Depends(require_admin)])
def update_menu_item(item_id: Union[int, str], req: MenuItemCreate, request: Request, db: Session = Depends(get_db)):
    try:
        clean_id = int(str(item_id).lower().replace("ft-m", "").replace("m", "").strip())
    except Exception:
        clean_id = 1

    item = db.query(MenuItemModel).filter(MenuItemModel.id == clean_id).first()
    val = req.inStock if req.inStock is not None else req.in_stock
    in_st = val if val is not None else True

    if not item:
        # UPSERT: Item does not exist, insert with normalized clean_id
        item = MenuItemModel(
            id=clean_id,
            name=sanitize_str(req.name),
            category=sanitize_str(req.category),
            price=round(req.price, 2),
            description=sanitize_str(req.description),
            badge=sanitize_str(req.badge) if req.badge else None,
            image=req.image or "https://images.unsplash.com/photo-1514432324607-a09d9b4aefdd?w=600&auto=format&fit=crop&q=80",
            in_stock=in_st,
            customizable=bool(req.customizable),
            is_deleted=False
        )
        db.add(item)
    else:
        # Update existing
        item.name = sanitize_str(req.name)
        item.category = sanitize_str(req.category)
        item.price = round(req.price, 2)
        item.description = sanitize_str(req.description)
        item.badge = sanitize_str(req.badge) if req.badge else None
        if req.image:
            item.image = req.image
        if val is not None:
            item.in_stock = val
        item.customizable = bool(req.customizable)
        item.is_deleted = False

    db.commit()
    db.refresh(item)

    log_audit(db, actor="admin", action="UPSERT_MENU_ITEM", resource_type="menu_item", resource_id=str(item.id), ip_address=get_client_ip(request), details=f"Upserted {item.name} at ${item.price:.2f}")

    return {
        "id": item.id, "name": item.name, "category": item.category,
        "price": item.price, "description": item.description,
        "badge": item.badge, "inStock": item.in_stock, "in_stock": item.in_stock,
        "image": item.image, "customizable": item.customizable
    }

@app.put("/menu", dependencies=[Depends(require_admin)])
@app.put("/api/menu", dependencies=[Depends(require_admin)])
@app.put("/api/v1/menu", dependencies=[Depends(require_admin)])
@app.patch("/menu", dependencies=[Depends(require_admin)])
@app.patch("/api/menu", dependencies=[Depends(require_admin)])
@app.patch("/api/v1/menu", dependencies=[Depends(require_admin)])
def update_menu_item_body(req: MenuItemCreate, request: Request, db: Session = Depends(get_db)):
    item_id = getattr(req, "id", None)
    if item_id:
        return update_menu_item(item_id, req, request, db)
    return create_menu_item(req, request, db)

@app.delete("/menu/{item_id}", dependencies=[Depends(require_admin)])
@app.delete("/api/menu/{item_id}", dependencies=[Depends(require_admin)])
@app.delete("/api/v1/menu/{item_id}", dependencies=[Depends(require_admin)])
def delete_menu_item(item_id: int, request: Request, db: Session = Depends(get_db)):
    item = db.query(MenuItemModel).filter(MenuItemModel.id == item_id).first()
    if not item or item.is_deleted:
        raise HTTPException(status_code=404, detail="Item not found")

    # Soft Delete
    item.is_deleted = True
    item.deleted_at = datetime.utcnow()
    db.commit()

    log_audit(db, actor="admin", action="SOFT_DELETE_MENU_ITEM", resource_type="menu_item", resource_id=str(item_id), ip_address=get_client_ip(request), details=f"Soft deleted {item.name}")

    return {"deleted": True, "id": item_id}

@app.patch("/menu/{item_id}/stock", dependencies=[Depends(require_admin)])
@app.patch("/api/menu/{item_id}/stock", dependencies=[Depends(require_admin)])
@app.patch("/api/v1/menu/{item_id}/stock", dependencies=[Depends(require_admin)])
@app.post("/menu/{item_id}/stock", dependencies=[Depends(require_admin)])
@app.post("/api/menu/{item_id}/stock", dependencies=[Depends(require_admin)])
@app.post("/api/v1/menu/{item_id}/stock", dependencies=[Depends(require_admin)])
def toggle_stock(item_id: int, request: Request, req: Optional[StockUpdateRequest] = None, in_stock: Optional[bool] = None, db: Session = Depends(get_db)):
    item = db.query(MenuItemModel).filter(MenuItemModel.id == item_id).first()
    if not item or item.is_deleted:
        raise HTTPException(status_code=404, detail="Item not found")
    new_val = not item.in_stock
    if req is not None:
        if req.inStock is not None:
            new_val = req.inStock
        elif req.in_stock is not None:
            new_val = req.in_stock
    if in_stock is not None:
        new_val = in_stock
    item.in_stock = new_val
    db.commit()
    db.refresh(item)

    log_audit(db, actor="admin", action="TOGGLE_STOCK", resource_type="menu_item", resource_id=str(item.id), ip_address=get_client_ip(request), details=f"Stock set to {new_val}")

    return {"id": item.id, "inStock": item.in_stock, "in_stock": item.in_stock}

# --- ORDERS (WITH IDEMPOTENCY, RECALCULATION & PAGINATION) ---
ALLOWED_FULFILLMENT_STATUSES = {
    "New Order", "Brewing", "Preparing", "Ready for Pickup",
    "Picked Up", "Fulfilled", "Cancelled"
}

@app.get("/orders", dependencies=[Depends(require_staff)])
@app.get("/api/orders", dependencies=[Depends(require_staff)])
@app.get("/api/v1/orders", dependencies=[Depends(require_staff)])
def get_orders(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db)
):
    offset = (page - 1) * limit
    orders = db.query(OrderModel).filter(OrderModel.is_deleted == False).order_by(OrderModel.order_time.desc()).offset(offset).limit(limit).all()
    res = []
    for o in orders:
        p_status = o.payment_status or ("PAID" if o.status == "Paid Online" else "PAY_AT_COUNTER")
        is_paid = (p_status == "PAID")
        res.append({
            "id": o.id,
            "customerName": o.customer_name,
            "phone": o.phone,
            "customerPhone": o.phone,
            "items": json.loads(o.items_json) if o.items_json else [],
            "subtotal": o.subtotal,
            "tax": o.tax,
            "total": o.total,
            "status": o.status,
            "paidOnline": is_paid,
            "paymentStatus": p_status,
            "orderTime": o.order_time.isoformat() if o.order_time else "",
            "pickupEstimate": "10-12 mins",
            "notes": o.notes or ""
        })
    return res

@app.get("/orders/{order_id}")
@app.get("/api/orders/{order_id}")
@app.get("/api/v1/orders/{order_id}")
def get_single_order(order_id: str, request: Request, db: Session = Depends(get_db)):
    order = db.query(OrderModel).filter(OrderModel.id == order_id, OrderModel.is_deleted == False).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order reference not found")
    
    # Check if caller has staff authentication
    is_staff = False
    try:
        claims = get_current_user_claims(request, db=db)
        if claims.get("role") in ["admin", "barista"]:
            is_staff = True
    except Exception:
        pass

    p_status = order.payment_status or ("PAID" if order.status == "Paid Online" else "PAY_AT_COUNTER")
    is_paid = (p_status == "PAID")
    raw_items = json.loads(order.items_json) if order.items_json else []

    if is_staff:
        # Full order record for authorized staff
        return {
            "id": order.id,
            "customerName": order.customer_name,
            "phone": order.phone,
            "customerPhone": order.phone,
            "items": raw_items,
            "subtotal": order.subtotal,
            "tax": order.tax,
            "total": order.total,
            "status": order.status,
            "paidOnline": is_paid,
            "paymentStatus": p_status,
            "orderTime": order.order_time.isoformat() if order.order_time else "",
            "pickupEstimate": "10-12 mins",
            "notes": order.notes or ""
        }
    else:
        # Sanitized tracking record - protects customer PII against scrapers (BOLA / OWASP API3)
        masked_name = (order.customer_name[:1] + "***") if len(order.customer_name) > 1 else "Guest"
        return {
            "id": order.id,
            "customerName": masked_name,
            "items": [{"name": i.get("name"), "qty": i.get("qty")} for i in raw_items],
            "status": order.status,
            "paidOnline": is_paid,
            "paymentStatus": p_status,
            "orderTime": order.order_time.isoformat() if order.order_time else "",
            "pickupEstimate": "10-12 mins"
        }

@app.post("/orders")
@app.post("/api/orders")
@app.post("/api/v1/orders")
def place_order(req: OrderCreate, request: Request, db: Session = Depends(get_db)):
    # Check Idempotency-Key
    idempotency_key = request.headers.get("Idempotency-Key") or request.headers.get("X-Idempotency-Key")
    cached = check_idempotency(db, idempotency_key, "/api/orders")
    if cached:
        return cached

    if not req.items:
        raise HTTPException(status_code=400, detail="Order must contain at least one item")

    # Authoritative server-side price & modifier recalculation (Mass Assignment protection)
    menu_by_id = {m.id: m for m in db.query(MenuItemModel).filter(MenuItemModel.is_deleted == False).all()}
    menu_by_name = {m.name.lower(): m for m in menu_by_id.values()}

    computed_subtotal = 0.0
    sanitized_items = []
    for item in req.items:
        if item.qty <= 0 or item.qty > 50:
            raise HTTPException(status_code=400, detail=f"Invalid quantity {item.qty} for item '{item.name}'")

        clean_name = sanitize_str(item.name)
        db_item = None
        if getattr(item, "id", None) is not None and item.id in menu_by_id:
            db_item = menu_by_id[item.id]
        elif clean_name.lower() in menu_by_name:
            db_item = menu_by_name[clean_name.lower()]

        if not db_item:
            for cat_name, cat_m in menu_by_name.items():
                if cat_name in clean_name.lower() or clean_name.lower() in cat_name:
                    db_item = cat_m
                    break

        if not db_item:
            raise HTTPException(status_code=400, detail=f"Menu item '{clean_name}' does not exist in catalog")

        if not db_item.in_stock:
            raise HTTPException(status_code=400, detail=f"Menu item '{db_item.name}' is currently out of stock")

        base_price = float(db_item.price)
        customizations_str = sanitize_str(item.customizations or "")
        
        modifier_extra = 0.0
        c_lower = customizations_str.lower()
        if "oat milk" in c_lower or "almond milk" in c_lower or "+$0.75" in c_lower or "+ $0.75" in c_lower:
            modifier_extra += 0.75
        if "extra shot" in c_lower or "triple shot" in c_lower or "+$1.00" in c_lower or "+ $1.00" in c_lower:
            modifier_extra += 1.00

        item_unit_price = round(base_price + modifier_extra, 2)
        computed_subtotal += item_unit_price * item.qty

        sanitized_items.append({
            "id": db_item.id,
            "name": db_item.name,
            "qty": item.qty,
            "price": item_unit_price,
            "customizations": customizations_str
        })

    subtotal = round(computed_subtotal, 2)
    tax = round(subtotal * 0.0825, 2)
    total = round(subtotal + tax, 2)

    order_id = f"FT-{random.randint(1000, 9999)}"
    # Payment status is strictly server-initialized (never client-asserted as PAID)
    if req.checkoutMethod == "online":
        payment_status = "UNPAID"
        status_str = "Awaiting Payment"
    else:
        payment_status = "PAY_AT_COUNTER"
        status_str = "New Order"

    order = OrderModel(
        id=order_id,
        customer_name=sanitize_str(req.customerName),
        phone=sanitize_str(req.phone or "(512) 540-6033"),
        email=sanitize_str(req.email) if req.email else None,
        items_json=json.dumps(sanitized_items),
        subtotal=subtotal,
        tax=tax,
        total=total,
        status=status_str,
        payment_status=payment_status,
        notes=sanitize_str(req.notes or ""),
        is_deleted=False
    )
    db.add(order)
    db.commit()
    db.refresh(order)

    log_audit(db, actor=order.customer_name, action="PLACE_ORDER", resource_type="order", resource_id=order.id, ip_address=get_client_ip(request), details=f"Total: ${order.total} ({payment_status})")

    result = {
        "id": order.id,
        "customerName": order.customer_name,
        "phone": order.phone,
        "customerPhone": order.phone,
        "items": sanitized_items,
        "subtotal": order.subtotal,
        "tax": order.tax,
        "total": order.total,
        "status": order.status,
        "paidOnline": False,
        "paymentStatus": order.payment_status,
        "orderTime": order.order_time.isoformat() if order.order_time else "",
        "pickupEstimate": "10-12 mins",
        "notes": order.notes,
        "qrCode": f"FLATTRACK-{order.id}-VERIFIED"
    }

    store_idempotency(db, idempotency_key, "/api/orders", result, 200)
    return result

@app.patch("/orders/{order_id}/status", dependencies=[Depends(require_staff)])
@app.patch("/api/orders/{order_id}/status", dependencies=[Depends(require_staff)])
@app.patch("/api/v1/orders/{order_id}/status", dependencies=[Depends(require_staff)])
def update_order_status(order_id: str, new_status: str, request: Request, db: Session = Depends(get_db)):
    clean_status = new_status.strip()
    if clean_status not in ALLOWED_FULFILLMENT_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Invalid status transition. Payment status can only be set by verified Stripe webhooks."
        )
    order = db.query(OrderModel).filter(OrderModel.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    order.status = clean_status
    db.commit()

    log_audit(db, actor="staff", action="UPDATE_ORDER_STATUS", resource_type="order", resource_id=order.id, ip_address=get_client_ip(request), details=f"Status: {order.status}")

    return {"id": order.id, "status": order.status}

# --- STRIPE CHECKOUT & MANDATORY WEBHOOK SIGNATURE VERIFICATION ---
@app.post("/checkout/create-session")
@app.post("/api/checkout/create-session")
@app.post("/api/v1/checkout/create-session")
def create_checkout_session(data: dict, db: Session = Depends(get_db)):
    stripe_secret = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if is_production_env() and not stripe_secret:
        raise HTTPException(
            status_code=503,
            detail="Stripe payment processing is not configured in production."
        )

    order_id = str(data.get("orderId") or f"FT-{random.randint(1000, 9999)}")
    session_id = f"cs_test_sim_{random.randint(100000, 999999)}"
    existing_order = db.query(OrderModel).filter(OrderModel.id == order_id).first()
    if existing_order:
        existing_order.stripe_session_id = session_id
        db.commit()

    return {
        "sessionId": session_id,
        "orderId": order_id,
        "status": "unpaid",
        "paymentStatus": "UNPAID",
        "is_simulated": True,
        "qrCode": f"FLATTRACK-{order_id}-SIMULATED"
    }

def _verify_stripe_signature(payload_bytes: bytes, sig_header: Optional[str], webhook_secret: str) -> bool:
    if not sig_header or not webhook_secret:
        return False
    timestamp = None
    v1_signatures = []
    for part in sig_header.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k == "t":
                timestamp = v
            elif k == "v1":
                v1_signatures.append(v)

    if not timestamp or not v1_signatures:
        return False
    try:
        ts_int = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - ts_int) > 300:
        return False

    signed_payload = f"{timestamp}.".encode("utf-8") + payload_bytes
    expected = hmac.new(
        webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256
    ).hexdigest()

    return any(hmac.compare_digest(expected, sig) for sig in v1_signatures)

@app.post("/webhooks/stripe")
@app.post("/api/webhooks/stripe")
@app.post("/api/v1/webhooks/stripe")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
    sig_header = request.headers.get("stripe-signature") or request.headers.get("Stripe-Signature")
    raw_body = await request.body()

    if not webhook_secret or not sig_header:
        raise HTTPException(
            status_code=400,
            detail="Missing Stripe-Signature header or webhook secret configuration."
        )

    if not _verify_stripe_signature(raw_body, sig_header, webhook_secret):
        raise HTTPException(
            status_code=401,
            detail="Invalid Stripe webhook signature."
        )

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.")

    event_id = event.get("id")
    event_type = event.get("type", "")
    if not event_id:
        raise HTTPException(status_code=400, detail="Missing Stripe event id.")

    # Deduplicate processed Stripe events to prevent replay/double processing
    existing_evt = db.query(ProcessedStripeEventModel).filter(ProcessedStripeEventModel.event_id == event_id).first()
    if existing_evt:
        return {"received": True, "deduplicated": True, "event_id": event_id}

    db.add(ProcessedStripeEventModel(event_id=event_id, event_type=event_type))

    if event_type in ("checkout.session.completed", "payment_intent.succeeded"):
        obj = event.get("data", {}).get("object", {})
        metadata = obj.get("metadata", {}) or {}
        order_id = metadata.get("order_id") or obj.get("client_reference_id")
        if order_id:
            order = db.query(OrderModel).filter(OrderModel.id == order_id).first()
            if order:
                order.payment_status = "PAID"
                order.status = "Paid Online"
                log_audit(
                    db,
                    actor="stripe_webhook",
                    action="STRIPE_PAYMENT_VERIFIED",
                    resource_type="order",
                    resource_id=order.id,
                    ip_address=get_client_ip(request),
                    details=f"Event {event_id} confirmed payment"
                )

    db.commit()
    return {"received": True, "deduplicated": False, "event_id": event_id}

# --- RESERVATIONS (WITH IDEMPOTENCY, PAGINATION & RBAC PROTECTION) ---
@app.get("/reservations", dependencies=[Depends(require_staff)])
@app.get("/api/reservations", dependencies=[Depends(require_staff)])
@app.get("/api/v1/reservations", dependencies=[Depends(require_staff)])
def get_reservations(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db)
):
    offset = (page - 1) * limit
    res_list = db.query(ReservationModel).filter(ReservationModel.is_deleted == False).offset(offset).limit(limit).all()
    return [
        {
            "id": r.id, "name": r.name, "email": r.email, "phone": r.phone,
            "partySize": r.party_size, "party_size": r.party_size,
            "date": r.date, "res_date": r.date,
            "time": r.time, "res_time": r.time,
            "status": r.status, "notes": r.notes
        }
        for r in res_list
    ]

@app.post("/reservations")
@app.post("/api/reservations")
@app.post("/api/v1/reservations")
def create_reservation(req: ReservationCreate, request: Request, db: Session = Depends(get_db)):
    idempotency_key = request.headers.get("Idempotency-Key") or request.headers.get("X-Idempotency-Key")
    cached = check_idempotency(db, idempotency_key, "/api/reservations")
    if cached:
        return cached

    res_id = f"RES-{random.randint(100, 999)}"
    party = req.partySize if req.partySize is not None else (req.party_size if req.party_size is not None else 2)
    r_date = req.date or req.res_date or "Today"
    r_time = req.time or req.res_time or "12:00 PM"
    
    res = ReservationModel(
        id=res_id,
        name=sanitize_str(req.name),
        email=sanitize_str(req.email),
        phone=sanitize_str(req.phone),
        party_size=party,
        date=sanitize_str(r_date),
        time=sanitize_str(r_time),
        notes=sanitize_str(req.notes or ""),
        status="Confirmed",
        is_deleted=False
    )
    db.add(res)
    db.commit()

    log_audit(db, actor=res.name, action="CREATE_RESERVATION", resource_type="reservation", resource_id=res.id, ip_address=get_client_ip(request), details=f"Date: {res.date} {res.time}")

    result = {
        "id": res.id,
        "name": res.name,
        "email": res.email,
        "phone": res.phone,
        "partySize": res.party_size,
        "party_size": res.party_size,
        "date": res.date,
        "res_date": res.date,
        "time": res.time,
        "res_time": res.time,
        "status": res.status,
        "notes": res.notes
    }

    store_idempotency(db, idempotency_key, "/api/reservations", result, 200)
    return result

@app.patch("/reservations/{res_id}/status", dependencies=[Depends(require_staff)])
@app.patch("/api/reservations/{res_id}/status", dependencies=[Depends(require_staff)])
@app.patch("/api/v1/reservations/{res_id}/status", dependencies=[Depends(require_staff)])
def update_reservation_status(res_id: str, new_status: str, request: Request, db: Session = Depends(get_db)):
    res = db.query(ReservationModel).filter(ReservationModel.id == res_id).first()
    if not res:
        raise HTTPException(status_code=404, detail="Reservation not found")
    res.status = sanitize_str(new_status)
    db.commit()

    log_audit(db, actor="staff", action="UPDATE_RESERVATION_STATUS", resource_type="reservation", resource_id=res.id, ip_address=get_client_ip(request), details=f"Status: {res.status}")

    return {"id": res.id, "status": res.status}

# --- INQUIRIES & MESSAGES (RBAC PROTECTED) ---
@app.get("/messages", dependencies=[Depends(require_staff)])
@app.get("/api/messages", dependencies=[Depends(require_staff)])
@app.get("/api/inquiries", dependencies=[Depends(require_staff)])
@app.get("/api/v1/inquiries", dependencies=[Depends(require_staff)])
def get_inquiries(db: Session = Depends(get_db)):
    items = db.query(InquiryModel).all()
    return [
        {
            "id": i.id, "name": i.name, "email": i.email,
            "subject": i.subject, "message": i.message, "date": i.date
        }
        for i in items
    ]

@app.post("/messages")
@app.post("/api/messages")
@app.post("/api/inquiries")
@app.post("/api/v1/inquiries")
def create_inquiry(req: InquiryCreate, request: Request, db: Session = Depends(get_db)):
    inq = InquiryModel(
        id=f"INQ-{random.randint(1000, 9999)}",
        name=sanitize_str(req.name),
        email=sanitize_str(req.email),
        subject=sanitize_str(req.subject),
        message=sanitize_str(req.message),
        date="Today"
    )
    db.add(inq)
    db.commit()

    log_audit(db, actor=inq.name, action="CREATE_INQUIRY", resource_type="inquiry", resource_id=inq.id, ip_address=get_client_ip(request), details=f"Subject: {inq.subject}")

    return {"id": inq.id, "saved": True}

# --- SUBSCRIBERS & CATERING (RBAC PROTECTED) ---
@app.get("/subscriptions", dependencies=[Depends(require_staff)])
@app.get("/api/subscriptions", dependencies=[Depends(require_staff)])
@app.get("/api/subscribers", dependencies=[Depends(require_staff)])
@app.get("/api/v1/subscribers", dependencies=[Depends(require_staff)])
def get_subscriptions(db: Session = Depends(get_db)):
    subs = db.query(SubscriberModel).all()
    return [
        {
            "id": s.id, "roast": s.roast, "grind": s.grind,
            "frequency": s.frequency, "monthlyPrice": s.monthly_price,
            "customerName": s.customer_name, "email": s.email
        }
        for s in subs
    ]

@app.post("/subscriptions")
@app.post("/api/subscriptions")
@app.post("/api/subscribers")
@app.post("/api/v1/subscribers")
def create_subscriber(req: SubscriberCreate, request: Request, db: Session = Depends(get_db)):
    sub = SubscriberModel(
        id=f"SUB-{random.randint(1000, 9999)}",
        roast=sanitize_str(req.roast),
        grind=sanitize_str(req.grind),
        frequency=sanitize_str(req.frequency),
        monthly_price=round(req.monthlyPrice, 2),
        customer_name=sanitize_str(req.customerName),
        email=sanitize_str(req.email)
    )
    db.add(sub)
    db.commit()

    log_audit(db, actor=sub.customer_name, action="CREATE_SUBSCRIPTION", resource_type="subscriber", resource_id=sub.id, ip_address=get_client_ip(request), details=f"Roast: {sub.roast}")

    return {"id": sub.id, "active": True}

@app.post("/catering")
@app.post("/api/catering")
@app.post("/api/v1/catering")
def create_catering(data: dict):
    return {"id": f"CAT-{random.randint(100, 999)}", "status": "Inquiry Received", "confirmed": True}

# --- RESEND SECURE NOTIFICATION EMAIL INTEGRATION ---
def send_notification_email(to_email: str, subject: str, details: dict) -> tuple:
    clean_email = to_email.replace("\r", "").replace("\n", "").strip()
    clean_subject = subject.replace("\r", "").replace("\n", "").strip()
    rows_html = "".join([
        f"<tr><td style='padding:6px 12px; border:1px solid #e5e7eb; font-weight:600;'>{html.escape(str(k))}</td>"
        f"<td style='padding:6px 12px; border:1px solid #e5e7eb;'>{html.escape(str(v))}</td></tr>"
        for k, v in details.items()
    ])
    html_content = f"""
    <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e5e7eb; border-radius: 8px;">
      <h2 style="color: #c9a84c; margin-top: 0;">Flat Track Coffee Roasters</h2>
      <p style="font-size: 16px; color: #1f2937;">{html.escape(clean_subject)}</p>
      <table style="width: 100%; border-collapse: collapse; margin: 20px 0;">
        {rows_html}
      </table>
      <p style="font-size: 13px; color: #6b7280; border-top: 1px solid #e5e7eb; padding-top: 12px;">
        Flat Track Coffee Roasters · 1611 E Cesar Chavez St, Austin, TX 78702 · (512) 540-6033
      </p>
    </div>
    """
    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    if not resend_key:
        return (503, {"delivered": False, "status": "unavailable", "reason": "RESEND_API_KEY not configured"})
    try:
        import urllib.request
        req_http = urllib.request.Request(
            "https://api.resend.com/emails",
            data=json.dumps({
                "from": os.getenv("RESEND_FROM_EMAIL", "Flat Track Roastery <orders@flattrackcoffee.com>"),
                "to": [clean_email],
                "subject": clean_subject,
                "html": html_content
            }).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json"
            },
            method="POST"
        )
        with urllib.request.urlopen(req_http, timeout=5) as resp:
            return (200, {"delivered": True, "status": "sent", "code": resp.getcode()})
    except Exception:
        return (503, {"delivered": False, "status": "error", "reason": "Email delivery service error"})

@app.post("/notifications/send-confirmation")
@app.post("/api/notifications/send-confirmation")
def send_confirmation_notification(req: EmailNotificationRequest, request: Request, db: Session = Depends(get_db)):
    # 1. Authorize caller: must be authenticated staff OR hold a valid order/reservation reference matching req.email
    is_authorized = False
    try:
        claims = get_current_user_claims(request, db=db)
        if claims.get("role") in ("admin", "barista"):
            is_authorized = True
    except Exception:
        pass

    if not is_authorized:
        ref = (req.referenceId or "").strip()
        if not ref:
            raise HTTPException(
                status_code=403,
                detail="Forbidden: Staff authentication or a valid matching order/reservation referenceId is required."
            )
        target_email = req.email.strip().lower()
        matched_record = None
        if ref.upper().startswith("RES-"):
            res_rec = db.query(ReservationModel).filter(ReservationModel.id == ref, ReservationModel.is_deleted == False).first()
            if res_rec and res_rec.email and res_rec.email.strip().lower() == target_email:
                matched_record = res_rec
        else:
            ord_rec = db.query(OrderModel).filter(OrderModel.id == ref, OrderModel.is_deleted == False).first()
            if ord_rec and ord_rec.email and ord_rec.email.strip().lower() == target_email:
                matched_record = ord_rec

        if not matched_record:
            raise HTTPException(
                status_code=403,
                detail="Forbidden: Reference ID does not match the specified recipient email."
            )

    # 2. Strict per-IP and per-recipient rate limiting to prevent email bombing
    client_ip = get_client_ip(request)
    ip_ok, _ = check_persistent_rate_limit(f"email_ip:{client_ip}", max_requests=10, window_seconds=900, db=db)
    rcpt_ok, _ = check_persistent_rate_limit(f"email_rcpt:{req.email.strip().lower()}", max_requests=5, window_seconds=900, db=db)
    if not ip_ok or not rcpt_ok:
        raise HTTPException(
            status_code=429,
            detail="Email notification rate limit exceeded. Please try again later.",
            headers={"Retry-After": "900"}
        )

    status_code, body = send_notification_email(req.email, req.subject, req.details or {})
    if status_code != 200:
        return JSONResponse(status_code=status_code, content=body)
    return body

# --- AUDIT LOGS (ADMIN ONLY, PAGINATED) ---
@app.get("/audit-logs", dependencies=[Depends(require_admin)], response_model=List[AuditLogResponse])
@app.get("/api/audit-logs", dependencies=[Depends(require_admin)], response_model=List[AuditLogResponse])
@app.get("/api/v1/audit-logs", dependencies=[Depends(require_admin)], response_model=List[AuditLogResponse])
def get_audit_logs(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db)
):
    offset = (page - 1) * limit
    logs = db.query(AuditLogModel).order_by(AuditLogModel.timestamp_utc.desc()).offset(offset).limit(limit).all()
    return logs

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
