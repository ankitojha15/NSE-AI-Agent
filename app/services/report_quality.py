"""Quality checks shared by the scheduler and saved comparison reports."""

from datetime import datetime, timedelta, timezone


def quarter_end(value):
    try:
        day = datetime.strptime(value, "%d-%b-%Y").date()
    except (ValueError, TypeError):
        return None
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    if day <= today and day.month % 3 == 0 and (day + timedelta(days=1)).day == 1:
        return day
    return None


def extreme_sales(current, prior):
    """Flag large ratios in either direction. Never infer a conversion factor."""
    if not all(isinstance(x, (int, float)) and x > 0 for x in (current, prior)):
        return False
    return max(current, prior) > 100 * min(current, prior)


def review_reasons(comparison, expected_end):
    reasons = []
    latest = (comparison.get("periods") or {}).get("latest") or {}
    end = quarter_end(latest.get("to"))
    if not end or not expected_end or end != expected_end:
        reasons.append("reporting_period_mismatch")
    for key in ("qoq", "yoy"):
        sales = comparison.get(key, {}).get("sales", {})
        if extreme_sales(sales.get("latest"), sales.get("previous")):
            reasons.append(f"{key}_sales_ratio_over_100")
    return reasons


def audit_saved_report(report):
    """Reclassify previously complete rows without altering reported values."""
    rows = report["companies"]
    dates = (quarter_end(((r.get("comparison") or {}).get("periods", {}).get("latest")
                          or {}).get("to")) for r in rows)
    expected = max(filter(None, dates), default=None)
    report["target_quarter_end"] = expected.isoformat() if expected else None
    for row in rows:
        if row["status"] == "ok":
            reasons = review_reasons(row["comparison"], expected)
            if reasons:
                row.update(status="needs_review", review_reasons=reasons,
                           error=", ".join(reasons))
    report["companies_success"] = sum(r["status"] == "ok" for r in rows)
    report["companies_review"] = sum(r["status"] == "needs_review" for r in rows)
    return report
