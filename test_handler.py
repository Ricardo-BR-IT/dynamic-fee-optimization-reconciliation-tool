import decimal
import datetime
import pytest

from handler import execute_action, handle_webhook

def test_calculate_dynamic_fees_pix_d14_sample_payload():
    payload = {
        "transaction_amount": 1500.0,
        "payment_method": "PIX",
        "settlement_period": "D+14",
        "chargeback_evidence": True,
        "currency": "BRL"
    }
    tenant_ctx = {}
    result = execute_action("calculate_dynamic_fees", payload, tenant_ctx)
    assert result["action"] == "calculate_dynamic_fees"
    assert result["status"] == "ok"
    breakdown = result["breakdown"]
    details = result["details"]
    # Fee percent for PIX D+14 is 0.0099, fixed fee is 0.00
    expected_fee = round(1500.0 * 0.0099, 2)
    expected_net = round(1500.0 - expected_fee, 2)
    assert breakdown["gross_amount"] == 1500.0
    assert breakdown["fee_amount"] == expected_fee
    assert breakdown["net_amount"] == expected_net
    assert breakdown["settlement_period"] == "D+14"
    assert breakdown["currency"] == "BRL"
    # Liberation date is today + 14 days
    liberation_days = 14
    expected_date = (datetime.date.today() + datetime.timedelta(days=liberation_days)).isoformat()
    assert breakdown["liberation_date"] == expected_date
    assert details["fee_percent"] == 0.0099
    assert details["fixed_fee"] == 0.0
    assert details["fee_amount"] == expected_fee
    assert details["net_amount"] == expected_net
    assert details["gross_amount"] == 1500.0
    assert details["settlement_period"] == "D+14"
    assert details["payment_method"] == "PIX"

def test_reconcile_settlements_and_generate_chargeback_reports_edge_cases():
    # Edge case: net mismatch, decimals, missing fields
    transactions = [
        {"net_amount": 100.00},
        {"net_amount": "99.99"},
        {"net_amount": 0.01},
        {},  # missing net_amount, should be treated as 0
    ]
    expected_net = decimal.Decimal("200.00")
    payload = {"transactions": transactions, "expected_net": expected_net}
    tenant_ctx = {}
    result = execute_action("reconcile_settlements", payload, tenant_ctx)
    assert result["action"] == "reconcile_settlements"
    assert result["status"] == "matched"  # sum is exactly 200.00
    reconciliation = result["reconciliation"]
    assert reconciliation["expected_net"] == 200.0
    assert reconciliation["actual_net"] == 200.0
    assert reconciliation["difference"] == 0.0
    assert reconciliation["status"] == "matched"
    assert reconciliation["transactions_count"] == 4

    # Chargeback report edge: strong and weak evidence, missing fields
    chargebacks = [
        {"id": "cb1", "amount": 100.0, "evidence": {"receipt": True, "delivery_proof": True, "customer_communication": True, "signature": True}},
        {"id": "cb2", "amount": 50.0, "evidence": {"receipt": True}},  # weak
        {"id": "cb3", "amount": 25.0, "evidence": {}},  # weak
        {"id": "cb4", "amount": 10.0, "evidence": {"delivery_proof": True, "customer_communication": True}},  # weak
    ]
    payload = {"chargebacks": chargebacks}
    result = execute_action("generate_chargeback_reports", payload, tenant_ctx)
    assert result["action"] == "generate_chargeback_reports"
    assert result["status"] == "ok"
    report = result["report"]
    summary = result["summary"]
    assert len(report) == 4
    strong = [r for r in report if r["status"] == "strong"]
    weak = [r for r in report if r["status"] == "weak"]
    assert summary["total"] == 4
    assert summary["strong_evidence"] == 1
    assert summary["weak_evidence"] == 3
    # Check evidence scores
    assert strong[0]["evidence_score"] == 1.0
    assert weak[0]["evidence_score"] == 0.4
    assert weak[1]["evidence_score"] == 0.0
    assert weak[2]["evidence_score"] == 0.5

def test_handle_webhook_subscription_dunning_and_settlement():
    tenant_ctx = {}
    # Test subscription_dunning event
    event_type = "invoice.payment_failed"
    payload = {
        "user_id": "user-123",
        "amount_due": 200.0,
    }
    result = handle_webhook(event_type, payload, tenant_ctx)
    assert result["handled"] is True
    assert result["event_type"] == event_type
    assert result["classification"] == "subscription_dunning"
    assert result["dunning_action"] == "pix_fallback_initiated"
    breakdown = result["breakdown"]
    assert breakdown["gross_amount"] == 200.0
    assert breakdown["currency"] == "BRL"
    assert result["details"]["payment_method"] == "PIX"
    # Test settlement event
    event_type = "orders/paid"
    payload = {
        "transactions": [
            {"net_amount": 100.0},
            {"net_amount": 50.0}
        ],
        "expected_net": 150.0
    }
    result = handle_webhook(event_type, payload, tenant_ctx)
    assert result["handled"] is True
    assert result["event_type"] == event_type
    assert result["classification"] == "settlement"
    reconciliation = result["reconciliation"]
    assert reconciliation["actual_net"] == 150.0
    assert reconciliation["expected_net"] == 150.0
    assert reconciliation["status"] == "matched"

def test_invalid_and_boundary_values_resilience():
    tenant_ctx = {}
    # Zero/negative amount
    payload = {
        "transaction_amount": 0,
        "payment_method": "PIX",
        "settlement_period": "D+0",
        "currency": "BRL"
    }
    with pytest.raises(ValueError):
        execute_action("calculate_dynamic_fees", payload, tenant_ctx)
    payload["transaction_amount"] = -100
    with pytest.raises(ValueError):
        execute_action("calculate_dynamic_fees", payload, tenant_ctx)
    # Invalid currency
    payload["transaction_amount"] = 100
    payload["currency"] = "USD"
    with pytest.raises(ValueError):
        execute_action("calculate_dynamic_fees", payload, tenant_ctx)
    # Invalid action
    payload["currency"] = "BRL"
    result = execute_action("nonexistent_action", payload, tenant_ctx)
    assert result["status"] == "unsupported_action"
    # Invalid payload type
    with pytest.raises(ValueError):
        execute_action("calculate_dynamic_fees", "not_a_dict", tenant_ctx)
    # Reconcile settlements: missing transactions or expected_net
    with pytest.raises(ValueError):
        execute_action("reconcile_settlements", {"transactions": []}, tenant_ctx)
    with pytest.raises(ValueError):
        execute_action("reconcile_settlements", {"expected_net": 10}, tenant_ctx)
    # Chargeback reports: chargebacks not a list
    with pytest.raises(ValueError):
        execute_action("generate_chargeback_reports", {"chargebacks": "notalist"}, tenant_ctx)
    # handle_webhook: unknown event type
    result = handle_webhook("unknown_event", {}, tenant_ctx)
    assert result["handled"] is False
    assert result["classification"] == "unknown"
    assert "message" in result