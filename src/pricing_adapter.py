"""Bridge between the estimator's ``EstimateResult`` and the pricing engine.

The legacy rate card (``src/rates.py``) still prices the original markets.
JSON-backed markets are priced here, after the take-off has produced its
quantities.  This keeps the existing estimator and API contract untouched
while allowing new markets to use grade-aware rate cards.

The adapter also performs optional display-currency conversion for both
legacy and JSON markets, so the UI's display-currency selector behaves the
same everywhere.
"""

from __future__ import annotations

import logging

from .estimator import EstimateResult
from .fx import get_fx
from .pricing import BoqItem, load_markets, price_boq

logger = logging.getLogger(__name__)

CATEGORY_BY_CODE = {
    "CONC_STRUCT": "Concrete",
    "REBAR_FIX": "Reinforcement",
    "FORMWORK": "Formwork",
    "BLOCKWORK_200": "Masonry",
}

# The take-off reports steel in tonnes as "t"; keep that familiar display unit.
DISPLAY_UNIT_BY_CODE = {
    "REBAR_FIX": "t",
}

CATEGORY_ORDER = ("Concrete", "Reinforcement", "Formwork", "Masonry")


def is_priced_market(market: str | None) -> bool:
    """True when ``market`` has a JSON rate card."""
    return bool(market and market in load_markets())


def apply_pricing(result: EstimateResult, display_currency: str | None = None) -> EstimateResult:
    """Reprice ``result`` for its market and optionally add a display total.

    JSON markets replace the BOQ, totals and currency with the market's own
    values.  Legacy markets keep their existing BOQ and only gain a display
    conversion when one was requested.  The function is intentionally
    forgiving: a pricing/FX failure is recorded as a warning and the original
    estimate is returned.
    """
    display_currency = (display_currency or "").strip().upper() or None
    markets = load_markets()
    market = markets.get(result.market)
    if market is None:
        _apply_display_conversion(result, display_currency)
        return result

    try:
        _apply_market_pricing(result, market, display_currency)
    except Exception as exc:  # never lose the legacy estimate to a rate card
        logger.exception("Could not apply rate market %s: %s", result.market, exc)
        _add_warning(
            result,
            f"Could not apply the {result.market} rate card ({exc}); "
            "the estimate is shown with the legacy rates.",
        )
        _apply_display_conversion(result, display_currency)
    return result


def _build_items(result: EstimateResult) -> list[BoqItem]:
    quantities = result.quantities or {}
    concrete_m3 = float(quantities.get("concrete_m3") or 0)
    steel_t = float(quantities.get("steel_t") or 0)
    if steel_t <= 0:
        steel_t = float(quantities.get("steel_kg") or 0) / 1000.0
    formwork_m2 = float(quantities.get("formwork_m2") or 0)

    masonry_m2 = float(quantities.get("masonry_m2") or 0)
    masonry_m3 = float(quantities.get("masonry_m3") or 0)
    if masonry_m2 <= 0 and masonry_m3 > 0:
        thickness_m = float(getattr(result, "wall_thickness_mm", 230) or 230) / 1000.0
        if thickness_m > 0:
            masonry_m2 = masonry_m3 / thickness_m

    concrete_grade = getattr(result, "concrete_grade", "") or None
    steel_grade = getattr(result, "steel_grade", "") or None

    items: list[BoqItem] = []
    if concrete_m3 > 0:
        items.append(
            BoqItem(
                "CONC_STRUCT",
                f"{concrete_grade or 'Structural'} ready-mix concrete",
                concrete_m3,
                "m3",
                concrete_grade,
            )
        )
    if steel_t > 0:
        items.append(
            BoqItem(
                "REBAR_FIX",
                f"{steel_grade or 'Reinforcement'} reinforcement steel",
                steel_t,
                "tonne",
                steel_grade,
            )
        )
    if formwork_m2 > 0:
        items.append(BoqItem("FORMWORK", "Formwork / shuttering", formwork_m2, "m2"))
    if masonry_m2 > 0:
        items.append(
            BoqItem(
                "BLOCKWORK_200",
                "200 mm blockwork in walls",
                masonry_m2,
                "m2",
            )
        )
    return items


def _apply_market_pricing(
    result: EstimateResult,
    market: dict,
    display_currency: str | None,
) -> None:
    items = _build_items(result)
    fx_rates = None
    if display_currency and display_currency != market["currency"]:
        fx_rates = get_fx()

    priced = price_boq(
        items,
        str(result.market),
        display_currency=display_currency,
        fx=fx_rates,
    )

    category_totals: dict[str, float] = {}
    boq: list[dict] = []
    for line in priced["lines"]:
        code = line.item.code
        category = CATEGORY_BY_CODE.get(code, code)
        notes: list[str] = []
        if line.market_grade and line.market_grade != line.item.grade:
            notes.append(f"market grade {line.market_grade}")
        if line.warnings:
            notes.extend(str(w) for w in line.warnings)

        if line.amount is None:
            notes.insert(0, "UNPRICED")
        else:
            category_totals[category] = category_totals.get(category, 0.0) + float(line.amount)

        boq.append(
            {
                "category": category,
                "item": line.item.description,
                "quantity": round(float(line.item.qty), 3),
                "unit": DISPLAY_UNIT_BY_CODE.get(code, line.item.unit),
                "rate": round(float(line.unit_rate), 2) if line.unit_rate is not None else 0.0,
                "amount": round(float(line.amount), 2) if line.amount is not None else 0.0,
                "detail": " · ".join(notes),
                "code": code,
                "grade": line.item.grade,
                "market_grade": line.market_grade,
                "priced": line.amount is not None,
            }
        )

    totals: dict[str, float] = {}
    for category in CATEGORY_ORDER:
        if category_totals.get(category, 0.0) > 0:
            totals[category] = category_totals[category]
    for field_name, label in (
        ("overhead", "Overhead"),
        ("profit", "Profit"),
        ("contingency", "Contingency"),
    ):
        value = float(priced.get(field_name, 0.0) or 0.0)
        if value > 0:
            totals[label] = value
    tax_amount = float(priced.get("tax", 0.0) or 0.0)
    if tax_amount > 0:
        totals[str(priced.get("tax_name") or "Tax")] = tax_amount

    result.boq = boq
    result.totals = totals
    result.grand_total = float(priced["total"])
    result.currency_symbol = str(priced["symbol"])
    result.currency_code = str(priced["currency"])
    result.currency_decimals = int(priced.get("decimals", 2) or 0)
    result.market_label = str(priced["market"])
    result.rates_status = str(priced.get("rates_status") or "")
    result.rates_as_of = priced.get("rates_as_of")
    result.banner = str(priced.get("banner") or "")
    result.display_currency = priced.get("display_currency")
    result.display_total = (
        float(priced["display_total"]) if priced.get("display_total") is not None else None
    )
    result.fx_rate = float(priced["fx_rate"]) if priced.get("fx_rate") is not None else None
    result.pricing = {
        "engine": "rate_markets",
        "market_key": str(result.market),
        "market_label": str(priced["market"]),
        "currency": str(priced["currency"]),
        "symbol": str(priced["symbol"]),
        "decimals": int(priced.get("decimals", 2) or 0),
        "rates_status": priced.get("rates_status"),
        "rates_as_of": priced.get("rates_as_of"),
        "source_note": priced.get("source_note"),
        "direct": float(priced["direct"]),
        "overhead": float(priced["overhead"]),
        "profit": float(priced["profit"]),
        "contingency": float(priced["contingency"]),
        "subtotal": float(priced["subtotal"]),
        "tax_name": priced.get("tax_name"),
        "tax": float(priced["tax"]),
        "total": float(priced["total"]),
        "unpriced_count": int(priced.get("unpriced_count", 0) or 0),
    }

    if priced.get("banner"):
        _add_warning(result, str(priced["banner"]))
    if priced.get("display_warning"):
        _add_warning(result, str(priced["display_warning"]))
    unpriced = int(priced.get("unpriced_count", 0) or 0)
    if unpriced:
        _add_warning(
            result,
            f"{unpriced} BOQ line(s) could not be priced in {priced['market']}; "
            "add a matching rate before issuing the estimate.",
        )
    for line in priced["lines"]:
        for warning in line.warnings:
            _add_warning(result, f"{line.item.description}: {warning}")

    result.assumptions = [
        note for note in result.assumptions if not note.startswith("Rates:")
    ]
    tax = market.get("tax") or {}
    tax_label = ""
    if tax:
        tax_label = (
            f"; {tax.get('name', 'tax')} {float(tax.get('pct', 0.0) or 0.0) * 100:.1f}%"
        )
    result.assumptions.append(
        f"Rates: {priced['market']} ({priced.get('rates_status', 'n/a')} rates"
        f"{', as of ' + str(priced['rates_as_of']) if priced.get('rates_as_of') else ''})."
    )
    if priced.get("source_note"):
        result.assumptions.append(f"Rate source: {priced['source_note']}")
    result.assumptions.append(
        "Markups: "
        f"overhead {float(market.get('overhead_pct', 0.0) or 0.0) * 100:.1f}%, "
        f"profit {float(market.get('profit_pct', 0.0) or 0.0) * 100:.1f}%, "
        f"contingency {float(market.get('contingency_pct', 0.0) or 0.0) * 100:.1f}%"
        f"{tax_label}."
    )
    if result.display_total is not None:
        result.assumptions.append(
            f"Display total: {result.display_currency} "
            f"{result.display_total:,.2f} at FX {result.fx_rate:.6g}."
        )


def _apply_display_conversion(result: EstimateResult, display_currency: str | None) -> None:
    if not display_currency or display_currency == result.currency_code:
        return
    fx_rates = get_fx()
    rate = (fx_rates or {}).get((result.currency_code, display_currency))
    if rate is None:
        _add_warning(
            result,
            f"No FX rate for {result.currency_code}->{display_currency}; "
            f"the total remains in {result.currency_code}.",
        )
        return
    result.display_currency = display_currency
    result.display_total = float(result.grand_total) * float(rate)
    result.fx_rate = float(rate)
    result.assumptions.append(
        f"Display total: {display_currency} {result.display_total:,.2f} "
        f"at FX {result.fx_rate:.6g}."
    )


def _add_warning(result: EstimateResult, warning: str) -> None:
    if warning and warning not in result.warnings:
        result.warnings.append(warning)


__all__ = ["apply_pricing", "is_priced_market"]
