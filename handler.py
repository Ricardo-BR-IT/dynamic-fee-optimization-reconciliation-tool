import math
import json
import hmac
import hashlib
import re
import datetime
import decimal
import statistics
from urllib.parse import urlparse, parse_qs

try:
    import httpx
except ImportError:
    httpx = None

# Mercado Pago Brazil Fee Table
FEE_TABLE = {
    "PIX": {
        "D+0": (decimal.Decimal("0.0099"), decimal.Decimal("0.00")),
        "D+14": (decimal.Decimal("0.0099"), decimal.Decimal("0.00")),
        "D+30": (decimal.Decimal("0.0099"), decimal.Decimal("0.00")),
    },
    "QR_CODE": {
        "D+0": (decimal.Decimal("0.0099"), decimal.Decimal("0.00")),
        "D+14": (decimal.Decimal("0.0079"), decimal.Decimal("0.00")),
        "D+30": (decimal.Decimal("0.0069"), decimal.Decimal("0.00")),
    },
    "CHECKOUT_TRANSPARENTE": {
        "D+0": (decimal.Decimal("0.0499"), decimal.Decimal("0.60")),
        "D+14": (decimal.Decimal("0.0399"), decimal.Decimal("0.60")),
        "D+30": (decimal.Decimal("0.0299"), decimal.Decimal("0.60")),
    },
}

LIBERATION_DAYS = {"D+0": 0, "D+14": 14, "D+30": 30}

def validate_cpf(cpf: str) -> bool:
    """Validate Brazilian CPF using mod-11 checksum."""
    cpf = re.sub(r'\D', '', cpf)
    if len(cpf) != 11 or cpf == cpf[0] * 11:
        return False
    for i in range(9, 11):
        value = sum(int(cpf[num]) * ((i + 1) - num) for num in range(0, i))
        check = ((value * 10) % 11) % 10
        if check != int(cpf[i]):
            return False
    return True

def validate_cnpj(cnpj: str) -> bool:
    """Validate Brazilian CNPJ using mod-11 checksum."""
    cnpj = re.sub(r'\D', '', cnpj)
    if len(cnpj) != 14 or cnpj == cnpj[0] * 14:
        return False
    def calc_digit(cnpj, digit):
        weights = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2] if digit == 1 else [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
        s = sum(int(cnpj[i]) * weights[i] for i in range(len(weights)))
        r = s % 11
        return '0' if r < 2 else str(11 - r)
    return cnpj[-2:] == calc_digit(cnpj, 1) + calc_digit(cnpj, 2)

def crc16_ccitt(data: str) -> str:
    """Calculate CRC16-CCITT for PIX BRCode validation."""
    crc = 0xFFFF
    for c in data:
        crc ^= ord(c) << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if (crc & 0x8000) else crc << 1
            crc &= 0xFFFF
    return f"{crc:04X}"

def calculate_fee(amount: decimal.Decimal, payment_method: str, settlement_period: str) -> dict:
    """Calculate Mercado Pago fee for given payment method and settlement period."""
    method = payment_method.upper()
    period = settlement_period.upper()
    if method not in FEE_TABLE or period not in FEE_TABLE[method]:
        raise ValueError("Unsupported payment method or settlement period")
    percent, fixed = FEE_TABLE[method][period]
    fee = (amount * percent).quantize(decimal.Decimal("0.01")) + fixed
    net = (amount - fee).quantize(decimal.Decimal("0.01"))
    return {
        "fee_percent": float(percent),
        "fixed_fee": float(fixed),
        "fee_amount": float(fee),
        "net_amount": float(net),
        "gross_amount": float(amount),
        "settlement_period": period,
        "payment_method": method,
    }

def calculate_compound_interest(principal: decimal.Decimal, rate: decimal.Decimal, days: int) -> decimal.Decimal:
    """Calculate compound interest for overdue payments."""
    return (principal * ((1 + rate) ** days) - principal).quantize(decimal.Decimal("0.01"))

def hmac_sha256(secret: str, message: str) -> str:
    """Generate HMAC-SHA256 signature."""
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()

def classify_event(event_type: str) -> str:
    """Classify Mercado Pago webhook event types."""
    if event_type in ("invoice.payment_failed", "PAYMENT_OVERDUE"):
        return "subscription_dunning"
    elif event_type in ("orders/paid", "order.paid"):
        return "settlement"
    elif event_type in ("order.created", "orders/created"):
        return "order_created"
    elif event_type in ("chargeback.created", "chargeback.updated"):
        return "chargeback"
    return "unknown"

def chargeback_evidence_score(evidence: dict) -> float:
    """
    Score chargeback evidence.
    Strong evidence: receipt, delivery_proof, customer_communication, signature.
    """
    score = 0.0
    if evidence.get("receipt"):
        score += 0.4
    if evidence.get("delivery_proof"):
        score += 0.3
    if evidence.get("customer_communication"):
        score += 0.2
    if evidence.get("signature"):
        score += 0.1
    return round(min(score, 1.0), 2)

def reconcile_settlements(transactions: list, expected_net: decimal.Decimal) -> dict:
    """Reconcile settlements: compare expected net with actual net."""
    actual_net = sum(decimal.Decimal(str(t.get("net_amount", 0))) for t in transactions)
    diff = (actual_net - expected_net).quantize(decimal.Decimal("0.01"))
    status = "matched" if abs(diff) < decimal.Decimal("0.01") else "mismatch"
    return {
        "expected_net": float(expected_net),
        "actual_net": float(actual_net),
        "difference": float(diff),
        "status": status,
        "transactions_count": len(transactions),
    }

def fetch_mercadopago_transactions(access_token: str, start_date: str, end_date: str) -> list:
    """Fetch transactions from Mercado Pago API (if access_token present)."""
    if not httpx:
        return []
    url = f"https://api.mercadopago.com/v1/payments/search?range=date_created&begin_date={start_date}T00:00:00.000-03:00&end_date={end_date}T23:59:59.999-03:00"
    headers = {"Authorization": f"Bearer {access_token}"}
    with httpx.Client(timeout=10) as client:
        resp = client.get(url, headers=headers)
        if resp.status_code == 200:
            return resp.json().get("results", [])
    return []

def execute_action(action: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Execute supported actions:
    - calculate_dynamic_fees
    - reconcile_settlements
    - generate_chargeback_reports
    """
    decimal.getcontext().prec = 8
    action = action.lower()
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a dict")
    if action == "calculate_dynamic_fees":
        amount = decimal.Decimal(str(payload.get("transaction_amount", 0)))
        payment_method = payload.get("payment_method", "PIX")
        settlement_period = payload.get("settlement_period", "D+14")
        currency = payload.get("currency", "BRL")
        if amount <= 0 or currency != "BRL":
            raise ValueError("Invalid amount or currency")
        fee_info = calculate_fee(amount, payment_method, settlement_period)
        liberation_days = LIBERATION_DAYS.get(settlement_period.upper(), 14)
        liberation_date = (datetime.date.today() + datetime.timedelta(days=liberation_days)).isoformat()
        breakdown = {
            "gross_amount": fee_info["gross_amount"],
            "fee_amount": fee_info["fee_amount"],
            "net_amount": fee_info["net_amount"],
            "settlement_period": settlement_period,
            "liberation_date": liberation_date,
            "currency": currency,
        }
        status = "ok"
        return {
            "action": action,
            "status": status,
            "breakdown": breakdown,
            "details": fee_info,
        }
    elif action == "reconcile_settlements":
        transactions = payload.get("transactions")
        expected_net = payload.get("expected_net")
        if not isinstance(transactions, list) or expected_net is None:
            raise ValueError("transactions (list) and expected_net required")
        expected_net = decimal.Decimal(str(expected_net))
        result = reconcile_settlements(transactions, expected_net)
        return {
            "action": action,
            "status": result["status"],
            "reconciliation": result,
        }
    elif action == "generate_chargeback_reports":
        chargebacks = payload.get("chargebacks", [])
        if not isinstance(chargebacks, list):
            raise ValueError("chargebacks must be a list")
        report = []
        strong_count = 0
        weak_count = 0
        for cb in chargebacks:
            evidence = cb.get("evidence", {})
            score = chargeback_evidence_score(evidence)
            status = "strong" if score >= 0.7 else "weak"
            if status == "strong":
                strong_count += 1
            else:
                weak_count += 1
            report.append({
                "chargeback_id": cb.get("id"),
                "amount": cb.get("amount"),
                "evidence_score": score,
                "status": status,
            })
        summary = {
            "total": len(report),
            "strong_evidence": strong_count,
            "weak_evidence": weak_count,
        }
        return {
            "action": action,
            "status": "ok",
            "report": report,
            "summary": summary,
        }
    else:
        return {
            "action": action,
            "status": "unsupported_action",
            "message": f"Action '{action}' is not supported.",
        }

def handle_webhook(event_type: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Handle Mercado Pago webhook events, classify and process accordingly.
    """
    classification = classify_event(event_type)
    handled = True
    result = {}
    if classification == "subscription_dunning":
        user_id = payload.get("user_id")
        amount_due = payload.get("amount_due")
        if user_id and amount_due:
            pix_payload = {
                "transaction_amount": amount_due,
                "payment_method": "PIX",
                "settlement_period": "D+0",
                "currency": "BRL",
            }
            result = execute_action("calculate_dynamic_fees", pix_payload, tenant_ctx)
            result["dunning_action"] = "pix_fallback_initiated"
    elif classification == "settlement":
        transactions = payload.get("transactions", [])
        expected_net = payload.get("expected_net", 0)
        result = execute_action("reconcile_settlements", {
            "transactions": transactions,
            "expected_net": expected_net,
        }, tenant_ctx)
    elif classification == "chargeback":
        chargebacks = payload.get("chargebacks", [])
        result = execute_action("generate_chargeback_reports", {
            "chargebacks": chargebacks
        }, tenant_ctx)
    else:
        handled = False
        result = {"message": "Event type not handled."}
    return {
        "handled": handled,
        "event_type": event_type,
        "classification": classification,
        **result,
    }