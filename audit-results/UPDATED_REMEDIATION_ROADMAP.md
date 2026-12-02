# Updated Remediation Roadmap (Post-P1 Security Verification)

**Project:** Flat Track Coffee Roasters Platform (`01-austin-roasters-coffee`)  
**Branch:** `feature/security-hardening-p0-p1`  
**Last Updated:** December 2, 2026  

---

## Completed Phases (Verified & Tested on `feature/security-hardening-p0-p1`)

| Phase | Scope | Verification Evidence | Status |
| :--- | :--- | :--- | :--- |
| **Phase P0** | Remove obsolete `backend_server.py`; repair 4 defective reservation Google Calendar & `mailto:` anchors in `tier2/reserve.html` and `tier3/reserve.html`; fix `#res3-confirm-modal` `.is-open` visibility toggle. | `audit/verify_p0_links.py` (4/4 PASS); `audit/run_post_p1_regression.js` (WF-1 & WF-2 PASS). | **COMPLETED** |
| **Phase P1 (Auth & RBAC)** | Eliminate all hardcoded PINs & `?pin=` bypasses; enforce mandatory persistent `SECRET_KEY` (>=32 chars) in production; add `jti` claims + `POST /api/auth/logout` revocation; separate `admin` / `barista` / `customer` RBAC; block duplicate registration token issue. | `backend/run_tests.py` (23/23 PASS); `audit/post_p1_security_challenge.py` (SEC-A01..A06 PASS). | **COMPLETED** |
| **Phase P1 (Brute-Force & Edge IP)** | Replace in-memory lockout/rate-limit dicts with Upstash Redis + persistent SQLAlchemy tables (`LoginAttemptModel`, `RateLimitRecordModel`); track both normalized email & trusted edge IP (`x-vercel-forwarded-for`), neutralizing spoofed `X-Forwarded-For` headers. | `test_lockout_persists_across_restart_and_spoofed_xff` PASS; SEC-B01..B06 PASS. | **COMPLETED** |
| **Phase P1 (Privacy, BOLA & Logs)** | Guard all 7 private collections (`require_staff`); mask unauthenticated single-order lookups (`J***`, omit PII); mask emails in `audit_logs`; verify zero plaintext secrets/PII in logs. | `test_unauthenticated_cannot_access_orders_or_reservations_pii` PASS; SEC-C01..C06 PASS. | **COMPLETED** |
| **Phase P1 (Payment & Webhook Security)** | Remove `paidOnline`/`paid_online`/`payment_status` from `OrderCreate` (`422` on attempt); initialize orders strictly as `UNPAID` / `PAY_AT_COUNTER`; implement `POST /api/webhooks/stripe` HMAC-SHA256 verification + `ProcessedStripeEventModel` deduplication; label mock sessions `is_simulated: true`. | `test_client_cannot_forge_paid_online` PASS; `test_stripe_webhook_rejects_invalid_signature` PASS; `backend/test_extended.py` (8/8 PASS). | **COMPLETED** |
| **Phase P1 (Email & DOM XSS)** | Confirm zero active `formsubmit.co` references; lock `POST /api/notifications/send-confirmation` behind staff JWT or matching `(referenceId, email)` + per-IP/recipient limits + CRLF header rejection (`422`) + honest `503` error when `RESEND_API_KEY` unset; apply `escapeHtml()` across all frontend DOM templates. | `test_email_endpoint_blocks_open_relay_and_honest_failure` PASS; 2,268/2,268 regression checks PASS. | **COMPLETED** |

---

## Remaining Phases (Awaiting Explicit Client Approval)

### Phase P2-A: Managed PostgreSQL Migration (Documented, Pending Sign-Off)
- **Reference Plan:** [`audit-results/DATABASE_MIGRATION_PLAN.md`](./DATABASE_MIGRATION_PLAN.md)
- **Tasks:**
  1. Client selects Neon Serverless PostgreSQL (recommended) or Supabase and completes ownership setup.
  2. Provision `DATABASE_URL` in Vercel staging and production.
  3. Run schema creation + ETL migration + SHA-256 row verification.
  4. Verify order, reservation, revoked-token, and lockout persistence across Vercel serverless cold starts.

### Phase P2-B: Production Secrets, Live Stripe Checkout & Live Resend Cutover
- **Reference Blockers:** [`audit-results/REMAINING_PRODUCTION_BLOCKERS.md`](./REMAINING_PRODUCTION_BLOCKERS.md)
- **Tasks:**
  1. Provision all 8 required Vercel Environment Variables (`SECRET_KEY`, `DATABASE_URL`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `RESEND_API_KEY`, `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN`, `ALLOWED_ORIGINS`).
  2. Integrate live `stripe-python` `Checkout.Session.create()` redirect URL in `POST /api/checkout/create-session` and remove test simulation in production.
  3. Verify DNS (SPF/DKIM) on `flattrackcoffee.com` and run live Resend email test (`SEC-E02`).
  4. Merge `feature/security-hardening-p0-p1` to `main` and deploy to Vercel production.

### Phase P3: Operational Enhancements (Post-Launch)
- Multi-location East Austin inventory sync, thermal ESC/POS receipt daemon, and optional TOTP MFA for owner dashboard.
