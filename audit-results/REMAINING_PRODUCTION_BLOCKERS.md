# Remaining Production Launch Blockers

**Project:** Austin Coffee Roasters / Flat Track Coffee Roasters (`01-austin-roasters-coffee`)  
**Branch:** `feature/security-hardening-p0-p1`  
**Status:** **CODE-LEVEL SECURITY HARDENING COMPLETE — EXTERNAL INFRASTRUCTURE PROVISIONING REQUIRED BEFORE GO-LIVE**  
**Date:** December 2, 2026  

---

Although all software-level Phase P0 and Phase P1 security vulnerabilities have been remediated and verified in code on branch `feature/security-hardening-p0-p1`, the platform **MUST NOT** accept live customer transactions or go into commercial production until the following external infrastructure and provisioning blockers are resolved with client sign-off:

## 1. Ephemeral Filesystem Database (SQLite `/tmp/flattrack.db` on Vercel) — **CRITICAL BLOCKER**
- **Affected File:** `backend/database.py`
- **Problem:** When `VERCEL=1`, `DB_URL` currently points to `sqlite:////tmp/flattrack.db`. Serverless cold starts and parallel function instances wipe or diverge `/tmp`, causing lost customer orders, reservations, revoked JWT records, and persistent brute-force lockout counters.
- **Required Action (Awaiting Separate Client Approval):** Execute the approved Neon Serverless PostgreSQL migration documented in [`audit-results/DATABASE_MIGRATION_PLAN.md`](./DATABASE_MIGRATION_PLAN.md) and provision `DATABASE_URL` in Vercel.

## 2. Live Stripe Checkout Integration & Credential Provisioning — **CRITICAL BLOCKER**
- **Affected Files:** `backend/main.py` (`create_checkout_session`, `stripe_webhook`), `shared/components.js`
- **Problem:** `POST /api/checkout/create-session` currently returns a simulated non-production session (`is_simulated: true`, `paymentStatus: "UNPAID"`), and fails closed with `503` in production if `STRIPE_SECRET_KEY` is missing. Real Stripe Checkout URL redirection (`stripe-python` SDK) and live client-account keys (`STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`) are not yet provisioned.
- **Required Action:** Provision client Stripe account keys, replace the simulated `create-session` body with official `stripe.checkout.Session.create(...)` redirection, and register the production `/api/webhooks/stripe` endpoint in the Stripe Dashboard.

## 3. Production Environment Secret Configuration (`SECRET_KEY`) — **CRITICAL BLOCKER**
- **Affected File:** `backend/auth.py` (`resolve_secret_key()`)
- **Problem:** Production startup intentionally raises `RuntimeError` if `SECRET_KEY` is unset or `< 32` characters.
- **Required Action:** Generate a cryptographically random 64+ character `SECRET_KEY` and set it in Vercel Production & Preview Environment Variables before deployment.

## 4. Transactional Email Provider Provisioning (`RESEND_API_KEY`) — **HIGH BLOCKER**
- **Affected File:** `backend/main.py` (`send_notification_email`)
- **Problem:** Live Resend API delivery (`SEC-E02`) is `BLOCKED` locally because `RESEND_API_KEY` is not provisioned; the server honestly returns `503 Service Unavailable` (`delivered: false`).
- **Required Action:** Verify the `flattrackcoffee.com` sending domain (SPF/DKIM/DMARC records) in Resend and configure `RESEND_API_KEY` and `RESEND_FROM_EMAIL` in Vercel.

## 5. Multi-Region Distributed Redis (`UPSTASH_REDIS_REST_URL`) — **MEDIUM OPERATIONAL BLOCKER**
- **Affected File:** `backend/auth.py`
- **Problem:** Until PostgreSQL and/or Upstash Redis are provisioned in Vercel, cross-instance rate limits and lockouts rely on SQLite, which does not synchronize across isolated serverless workers.
- **Required Action:** Provision an Upstash Redis database via Vercel Marketplace and configure `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN`.

## 6. Vercel Production Deployment Sync — **HIGH BLOCKER**
- **Problem:** Live Vercel production (`01-austin-roasters-coffee.vercel.app/api`) has not yet been updated with the `feature/security-hardening-p0-p1` branch code (intentionally held pending user approval).
- **Required Action:** Merge approved branch to `main` and trigger production deployment only after completing Blockers 1–5.
