import os
import hmac
import hashlib
import secrets
import uuid
import json
import urllib.request
import jwt
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Tuple
from fastapi import HTTPException, Security, status, Request, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from database import SessionLocal, get_db
from models import RevokedTokenModel, LoginAttemptModel, RateLimitRecordModel

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 15
VALID_ROLES = {"admin", "barista", "customer"}


def is_production_env() -> bool:
    return (
        os.getenv("VERCEL") == "1"
        or os.getenv("ENV", "").strip().lower() == "production"
    )


def resolve_secret_key() -> str:
    configured = os.getenv("SECRET_KEY", "").strip()
    if is_production_env():
        if not configured or len(configured) < 32:
            raise RuntimeError(
                "FATAL SECURITY ERROR: Production environment requires a persistent SECRET_KEY "
                "environment variable with at least 32 characters."
            )
        return configured
    if configured and len(configured) >= 32:
        return configured
    # Ephemeral key permitted strictly in local dev / test mode
    return secrets.token_urlsafe(64)


SECRET_KEY = resolve_secret_key()

security = HTTPBearer(auto_error=False)

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_DURATION_SECONDS = 900  # 15 minutes


# --- OPTIONAL UPSTASH REDIS DISTRIBUTED STORE ---
def _upstash_cmd(command: List[str]) -> Optional[object]:
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        return None
    try:
        req = urllib.request.Request(
            url.rstrip("/"),
            data=json.dumps(command).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return body.get("result")
    except Exception:
        return None


def get_client_ip(request: Request) -> str:
    # On Vercel edge, trust x-vercel-forwarded-for (rightmost hop) or x-real-ip.
    if os.getenv("VERCEL") == "1":
        vff = request.headers.get("x-vercel-forwarded-for")
        if vff:
            hops = [h.strip() for h in vff.split(",") if h.strip()]
            if hops:
                return hops[-1]
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            return real_ip.strip()

    # Behind an explicitly configured number of trusted reverse proxies, use rightmost trusted hop.
    try:
        trusted_hops = int(os.getenv("TRUSTED_PROXY_COUNT", "0"))
    except ValueError:
        trusted_hops = 0

    if trusted_hops > 0:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            hops = [h.strip() for h in forwarded.split(",") if h.strip()]
            if len(hops) >= trusted_hops:
                return hops[-trusted_hops]

    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


def _normalize_lockout_keys(email_or_id: str, client_ip: Optional[str] = None) -> List[str]:
    keys = []
    if email_or_id:
        keys.append(f"acct:{email_or_id.strip().lower()}")
    if client_ip:
        keys.append(f"ip:{client_ip.strip()}")
    return keys


def check_login_lockout(
    identifier: str,
    client_ip: Optional[str] = None,
    db: Optional[Session] = None,
):
    now = time.time()
    keys = _normalize_lockout_keys(identifier, client_ip)
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    try:
        for key in keys:
            # 1. Check distributed Upstash Redis store if configured
            redis_lock = _upstash_cmd(["GET", f"lockout:{key}"])
            if redis_lock is not None:
                try:
                    locked_until_r = float(redis_lock)
                    if now < locked_until_r:
                        retry_after = max(1, min(LOCKOUT_DURATION_SECONDS, int(locked_until_r - now) + 1))
                        raise HTTPException(
                            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail=f"Too many failed login attempts. Account temporarily locked for {retry_after} seconds.",
                            headers={"Retry-After": str(retry_after)},
                        )
                except ValueError:
                    pass

            # 2. Check persistent SQLAlchemy LoginAttemptModel
            rec = db.query(LoginAttemptModel).filter(LoginAttemptModel.identifier == key).first()
            if rec:
                if rec.locked_until is not None:
                    if now < rec.locked_until:
                        retry_after = max(1, min(LOCKOUT_DURATION_SECONDS, int(rec.locked_until - now) + 1))
                        raise HTTPException(
                            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail=f"Too many failed login attempts. Account temporarily locked for {retry_after} seconds.",
                            headers={"Retry-After": str(retry_after)},
                        )
                    else:
                        # Lockout window expired: recover legitimate access automatically
                        rec.fail_count = 0
                        rec.locked_until = None
                        rec.window_start = now
                        rec.updated_at = now
                        db.commit()
    finally:
        if own_db:
            db.close()


def record_login_failure(
    identifier: str,
    client_ip: Optional[str] = None,
    db: Optional[Session] = None,
):
    now = time.time()
    keys = _normalize_lockout_keys(identifier, client_ip)
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    triggered_lockout = False
    try:
        for key in keys:
            # 1. Record in Upstash Redis when configured
            redis_count = _upstash_cmd(["INCR", f"fail_cnt:{key}"])
            if redis_count is not None:
                try:
                    cnt = int(redis_count)
                    if cnt == 1:
                        _upstash_cmd(["EXPIRE", f"fail_cnt:{key}", str(LOCKOUT_DURATION_SECONDS)])
                    if cnt >= MAX_FAILED_ATTEMPTS:
                        locked_until_ts = now + LOCKOUT_DURATION_SECONDS
                        _upstash_cmd(["SET", f"lockout:{key}", str(locked_until_ts), "EX", str(LOCKOUT_DURATION_SECONDS)])
                        triggered_lockout = True
                except ValueError:
                    pass

            # 2. Record in persistent SQLAlchemy table
            rec = db.query(LoginAttemptModel).filter(LoginAttemptModel.identifier == key).first()
            if not rec:
                rec = LoginAttemptModel(
                    identifier=key,
                    fail_count=1,
                    window_start=now,
                    locked_until=None,
                    updated_at=now,
                )
                db.add(rec)
            else:
                if (now - rec.window_start) > LOCKOUT_DURATION_SECONDS and (rec.locked_until is None or now >= rec.locked_until):
                    rec.fail_count = 1
                    rec.window_start = now
                    rec.locked_until = None
                else:
                    rec.fail_count += 1
                rec.updated_at = now

                if rec.fail_count >= MAX_FAILED_ATTEMPTS:
                    rec.locked_until = now + LOCKOUT_DURATION_SECONDS
                    triggered_lockout = True

        db.commit()
    finally:
        if own_db:
            db.close()

    if triggered_lockout:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Account temporarily locked for 15 minutes.",
            headers={"Retry-After": str(LOCKOUT_DURATION_SECONDS)},
        )


def record_login_success(
    identifier: str,
    client_ip: Optional[str] = None,
    db: Optional[Session] = None,
):
    keys = _normalize_lockout_keys(identifier, client_ip)
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    try:
        for key in keys:
            _upstash_cmd(["DEL", f"fail_cnt:{key}"])
            _upstash_cmd(["DEL", f"lockout:{key}"])
            rec = db.query(LoginAttemptModel).filter(LoginAttemptModel.identifier == key).first()
            if rec:
                db.delete(rec)
        db.commit()
    finally:
        if own_db:
            db.close()


def clear_all_lockouts(db: Optional[Session] = None):
    """Helper used only by test suites to isolate test cases."""
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True
    try:
        db.query(LoginAttemptModel).delete()
        db.query(RateLimitRecordModel).delete()
        db.commit()
    finally:
        if own_db:
            db.close()


def check_persistent_rate_limit(
    bucket_key: str,
    max_requests: int,
    window_seconds: int,
    db: Optional[Session] = None,
) -> Tuple[bool, int]:
    """
    Returns (allowed, remaining). Uses Upstash Redis if configured, else SQLAlchemy RateLimitRecordModel.
    """
    now = time.time()

    # 1. Try Upstash Redis
    redis_cnt = _upstash_cmd(["INCR", f"rl:{bucket_key}"])
    if redis_cnt is not None:
        try:
            cnt = int(redis_cnt)
            if cnt == 1:
                _upstash_cmd(["EXPIRE", f"rl:{bucket_key}", str(window_seconds)])
            remaining = max(0, max_requests - cnt)
            return (cnt <= max_requests, remaining)
        except ValueError:
            pass

    # 2. Fallback to persistent SQLAlchemy store
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    try:
        rec = db.query(RateLimitRecordModel).filter(RateLimitRecordModel.bucket_key == bucket_key).first()
        if not rec:
            rec = RateLimitRecordModel(
                bucket_key=bucket_key,
                count=1,
                window_start=now,
                updated_at=now,
            )
            db.add(rec)
            db.commit()
            return (True, max(0, max_requests - 1))

        if (now - rec.window_start) >= window_seconds:
            rec.count = 1
            rec.window_start = now
            rec.updated_at = now
            db.commit()
            return (True, max(0, max_requests - 1))

        if rec.count >= max_requests:
            return (False, 0)

        rec.count += 1
        rec.updated_at = now
        db.commit()
        return (True, max(0, max_requests - rec.count))
    except Exception:
        db.rollback()
        return (True, max_requests)
    finally:
        if own_db:
            db.close()


# --- SALTED PBKDF2-HMAC-SHA256 PASSWORD HASHING ---
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    iterations = 100000
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    ).hex()
    return f"pbkdf2:sha256:{iterations}${salt}${derived}"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not hashed_password:
        return False

    if hashed_password.startswith("pbkdf2:sha256:"):
        try:
            parts = hashed_password.split("$")
            if len(parts) == 3:
                algo_iter, salt, expected_hash = parts
                iterations = int(algo_iter.split(":")[2])
                calculated = hashlib.pbkdf2_hmac(
                    "sha256",
                    plain_password.encode("utf-8"),
                    salt.encode("utf-8"),
                    iterations,
                ).hex()
                return hmac.compare_digest(calculated, expected_hash)
        except Exception:
            return False

    legacy_salt = "flattrack_austin_tx_salt_2026"
    legacy_hash = hashlib.sha256((legacy_salt + plain_password).encode("utf-8")).hexdigest()
    return hmac.compare_digest(legacy_hash, hashed_password)


# --- JWT CREATION, REVOCATION & RBAC DECORATORS ---
def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    role = to_encode.get("role", "customer")
    if role not in VALID_ROLES:
        raise ValueError(f"Unsupported role: {role}")
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({
        "iat": now,
        "exp": expire,
        "jti": str(uuid.uuid4()),
        "role": role,
    })
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def revoke_token(jti: str, exp_timestamp: Optional[float] = None, db: Optional[Session] = None):
    now_ts = time.time()
    ttl = max(60, int((exp_timestamp or (now_ts + ACCESS_TOKEN_EXPIRE_MINUTES * 60)) - now_ts))
    _upstash_cmd(["SET", f"revoked_jti:{jti}", "1", "EX", str(ttl)])

    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True
    try:
        existing = db.query(RevokedTokenModel).filter(RevokedTokenModel.jti == jti).first()
        if not existing:
            exp_dt = datetime.utcfromtimestamp(exp_timestamp) if exp_timestamp else (datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
            db.add(RevokedTokenModel(jti=jti, expires_at=exp_dt))
            db.commit()
    except Exception:
        db.rollback()
    finally:
        if own_db:
            db.close()


def is_token_revoked(jti: str, db: Optional[Session] = None) -> bool:
    if not jti:
        return True
    if _upstash_cmd(["GET", f"revoked_jti:{jti}"]) == "1":
        return True

    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True
    try:
        rec = db.query(RevokedTokenModel).filter(RevokedTokenModel.jti == jti).first()
        return rec is not None
    finally:
        if own_db:
            db.close()


def extract_bearer_or_cookie_token(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = None,
) -> Optional[str]:
    auth_header = request.headers.get("Authorization") or request.headers.get("authorization")
    if auth_header and auth_header.startswith("Bearer "):
        return auth_header.split(" ", 1)[1].strip()
    if credentials and hasattr(credentials, "credentials") and credentials.credentials:
        return credentials.credentials
    return request.cookies.get("flattrack_access_token")


def get_current_user_claims(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security),
    db: Session = Depends(get_db),
) -> dict:
    token = extract_bearer_or_cookie_token(request, credentials)

    if token:
        try:
            payload = jwt.decode(
                token,
                SECRET_KEY,
                algorithms=[ALGORITHM],
                options={"require": ["exp", "iat", "jti", "sub", "role"]},
            )
        except jwt.ExpiredSignatureError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has expired. Please log in again.",
            )
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token.",
            )

        if payload.get("role") not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token role claim.",
            )

        # Ensure db session is usable even if called directly without FastAPI Depends
        db_session = db if isinstance(db, Session) else None
        if is_token_revoked(payload.get("jti"), db=db_session):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has been revoked. Please log in again.",
            )

        return payload

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication credentials required. Please provide a valid Bearer token.",
    )


def require_role(*allowed_roles: str):
    def role_checker(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = Security(security),
        db: Session = Depends(get_db),
    ) -> dict:
        claims = get_current_user_claims(request, credentials, db)
        user_role = claims.get("role")
        if user_role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: Action requires one of {allowed_roles} role(s)",
            )
        return claims

    return role_checker


require_admin = require_role("admin")
require_staff = require_role("admin", "barista")
