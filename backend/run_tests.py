import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_security import (
    setup_function,
    test_health_check,
    test_public_can_read_menu,
    test_unauthenticated_cannot_mutate_menu,
    test_admin_login_and_authenticated_mutation,
    test_brute_force_lockout_429,
    test_mass_assignment_and_server_side_total_recalculation,
    test_xss_input_sanitization,
    test_idempotency_key_duplicate_prevention,
    test_kds_role_authorization,
    test_audit_logging_and_pagination,
    test_menu_upsert_and_id_normalization,
    test_pin_bypass_is_completely_rejected,
    test_unauthenticated_cannot_access_orders_or_reservations_pii,
    test_customer_order_tracking_masks_pii,
    test_order_modifier_and_stock_validation,
    test_resend_notification_endpoint,
    test_production_requires_persistent_secret_key,
    test_revoked_jwt_cannot_be_reused,
    test_lockout_persists_across_restart_and_spoofed_xff,
    test_client_cannot_forge_paid_online,
    test_stripe_webhook_rejects_invalid_signature,
    test_email_endpoint_blocks_open_relay_and_honest_failure,
    test_cors_blocks_disallowed_origin
)

tests = [
    ("test_health_check", test_health_check),
    ("test_public_can_read_menu", test_public_can_read_menu),
    ("test_unauthenticated_cannot_mutate_menu", test_unauthenticated_cannot_mutate_menu),
    ("test_admin_login_and_authenticated_mutation", test_admin_login_and_authenticated_mutation),
    ("test_brute_force_lockout_429", test_brute_force_lockout_429),
    ("test_mass_assignment_and_server_side_total_recalculation", test_mass_assignment_and_server_side_total_recalculation),
    ("test_xss_input_sanitization", test_xss_input_sanitization),
    ("test_idempotency_key_duplicate_prevention", test_idempotency_key_duplicate_prevention),
    ("test_kds_role_authorization", test_kds_role_authorization),
    ("test_audit_logging_and_pagination", test_audit_logging_and_pagination),
    ("test_menu_upsert_and_id_normalization", test_menu_upsert_and_id_normalization),
    ("test_pin_bypass_is_completely_rejected", test_pin_bypass_is_completely_rejected),
    ("test_unauthenticated_cannot_access_orders_or_reservations_pii", test_unauthenticated_cannot_access_orders_or_reservations_pii),
    ("test_customer_order_tracking_masks_pii", test_customer_order_tracking_masks_pii),
    ("test_order_modifier_and_stock_validation", test_order_modifier_and_stock_validation),
    ("test_resend_notification_endpoint", test_resend_notification_endpoint),
    ("test_production_requires_persistent_secret_key", test_production_requires_persistent_secret_key),
    ("test_revoked_jwt_cannot_be_reused", test_revoked_jwt_cannot_be_reused),
    ("test_lockout_persists_across_restart_and_spoofed_xff", test_lockout_persists_across_restart_and_spoofed_xff),
    ("test_client_cannot_forge_paid_online", test_client_cannot_forge_paid_online),
    ("test_stripe_webhook_rejects_invalid_signature", test_stripe_webhook_rejects_invalid_signature),
    ("test_email_endpoint_blocks_open_relay_and_honest_failure", test_email_endpoint_blocks_open_relay_and_honest_failure),
    ("test_cors_blocks_disallowed_origin", test_cors_blocks_disallowed_origin)
]

print("=== RUNNING FASTAPI SECURITY & ROLE VERIFICATION TESTS ===")
passed = 0
failed = 0

for name, test_fn in tests:
    setup_function()
    try:
        test_fn()
        print(f"[PASS]: {name}")
        passed += 1
    except AssertionError as e:
        print(f"[FAIL]: {name} (AssertionError: {e})")
        failed += 1
    except Exception as e:
        print(f"[ERROR]: {name} ({type(e).__name__}: {e})")
        failed += 1

print(f"\nSummary: {passed} PASSED, {failed} FAILED out of {len(tests)} tests.")
if failed > 0:
    sys.exit(1)
