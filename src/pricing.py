"""Per-market pricing for Construction AI Estimation.

Quantities come from the existing take-off.  This module only prices them.

Rate markets are JSON files under ``src/rate_markets`` (the ``schema.json``
file is documentation, not a market).  A market may price a line directly
(``rate``) or by a grade-specific rate (``by_grade``).  Markups, contingency
and tax are applied in a fixed order:

    direct -> overhead -> profit -> contingency -> tax -> total

The module is deliberately independent of the estimator and the web layer so
it can be unit-tested on its own.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

BASE = Path(__file__).resolve().parent
MARKETS_DIR = BASE / "rate_markets"
GRADE_MAP_PATH = BASE / "grade_map.json"

# Common take-off spellings are normalised before the unit check.  The
# estimator reports steel in tonnes as "t"; the rate cards use "tonne".
_UNIT_ALIASES = {
    "t": "tonne",
    "ton": "tonne",
    "tons": "tonne",
    "tonnes": "tonne",
    "m²": "m2",
    "m³": "m3",
}

_REQUIRED_MARKET_KEYS = {
    "key",
    "label",
    "currency",
    "symbol",
    "decimals",
    "grade_system",
    "rates_status",
    "rates",
}


def _load_grade_map() -> dict[str, Any]:
    try:
        return json.loads(GRADE_MAP_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # a missing map should not stop the app booting
        logger.warning("Could not load grade map %s: %s", GRADE_MAP_PATH, exc)
        return {}


GRADE_MAP = _load_grade_map()


@dataclass
class BoqItem:
    code: str                      # e.g. "CONC_STRUCT", "REBAR_FIX"
    description: str
    qty: float
    unit: str                      # unit the take-off produced, e.g. "m3"
    grade: Optional[str] = None    # source grade as read from the drawing, e.g. "M25", "Fe500"


@dataclass
class PricedLine:
    item: BoqItem
    market_grade: Optional[str]
    unit_rate: Optional[float]
    amount: Optional[float]
    warnings: list = field(default_factory=list)


def load_markets() -> dict[str, dict[str, Any]]:
    """Load every rate market, skipping the schema and invalid files.

    Keeping this forgiving matters in deployment: one bad edited JSON should
    not take down the whole estimator or the market dropdown.
    """
    markets: dict[str, dict[str, Any]] = {}
    if not MARKETS_DIR.exists():
        logger.warning("Rate market directory not found: %s", MARKETS_DIR)
        return markets

    for path in sorted(MARKETS_DIR.glob("*.json")):
        if path.name == "schema.json":
            continue
        try:
            market = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("Could not read rate market %s: %s", path.name, exc)
            continue

        missing = _REQUIRED_MARKET_KEYS - set(market)
        if missing:
            logger.error("Rate market %s is missing keys: %s", path.name, sorted(missing))
            continue

        key = str(market.get("key") or path.stem)
        if key != path.stem:
            logger.warning(
                "Rate market %s declares key %r; using the declared key",
                path.name,
                key,
            )
        if key in markets:
            logger.error("Duplicate rate market key %r in %s; skipping", key, path.name)
            continue
        if not isinstance(market.get("rates"), dict):
            logger.error("Rate market %s has no rates object", path.name)
            continue
        markets[key] = market

    return markets


def market_catalog() -> dict[str, str]:
    """Return ``{market_key: label}`` for the UI dropdown."""
    return {key: str(market.get("label") or key) for key, market in load_markets().items()}


def get_market(market_key: str) -> dict[str, Any]:
    markets = load_markets()
    try:
        return markets[market_key]
    except KeyError as exc:
        raise KeyError(f"Unknown rate market: {market_key!r}") from exc


def _normalise_unit(unit: str | None) -> str:
    value = str(unit or "").strip().lower()
    return _UNIT_ALIASES.get(value, value)


def _grade_family(code: str) -> Optional[str]:
    if code.startswith("CONC"):
        return "concrete"
    if code.startswith("REBAR"):
        return "rebar"
    return None


def map_grade(code: str, grade: Optional[str], target_system: str):
    """Return ``(market_grade, warning)``.

    Falls back to the source grade when there is no mapping.  The mapping is
    for pricing only; it is not a structural substitution.
    """
    family = _grade_family(code)
    if not grade or not family:
        return grade, None
    if target_system == "india":
        return grade, None
    entry = (GRADE_MAP.get(family) or {}).get(grade)
    if entry and target_system in entry:
        return entry[target_system], entry.get(f"note_{target_system}")
    return grade, f"No grade mapping for {grade} -> {target_system}; using as-is"


def price_line(item: BoqItem, market: dict[str, Any]) -> PricedLine:
    rate_def = (market.get("rates") or {}).get(item.code)
    if rate_def is None:
        return PricedLine(
            item,
            item.grade,
            None,
            None,
            [f"No rate for {item.code} in {market['label']}"],
        )

    warnings: list[str] = []
    rate_unit = _normalise_unit(rate_def.get("unit"))
    item_unit = _normalise_unit(item.unit)
    if rate_unit != item_unit:
        return PricedLine(
            item,
            item.grade,
            None,
            None,
            [f"Unit mismatch: take-off {item.unit} vs rate {rate_def.get('unit')}"],
        )

    market_grade, note = map_grade(item.code, item.grade, market["grade_system"])
    if note:
        warnings.append(note)

    if "by_grade" in rate_def:
        rate = (rate_def.get("by_grade") or {}).get(market_grade)
        if rate is None:
            return PricedLine(
                item,
                market_grade,
                None,
                None,
                warnings + [f"No {market_grade} rate for {item.code}"],
            )
    else:
        rate = rate_def.get("rate")
        if rate is None:
            return PricedLine(
                item,
                market_grade,
                None,
                None,
                warnings + [f"No unit rate for {item.code}"],
            )

    rate = float(rate) * float(market.get("location_factor", 1.0) or 1.0)
    return PricedLine(item, market_grade, rate, item.qty * rate, warnings)


def price_boq(
    items: list[BoqItem],
    market_key: str,
    display_currency: Optional[str] = None,
    fx: Optional[dict] = None,
) -> dict[str, Any]:
    """Price ``items`` against one market and return a result dictionary."""
    market = get_market(market_key)
    lines = [price_line(item, market) for item in items]

    direct = sum(line.amount for line in lines if line.amount is not None)
    overhead = direct * float(market.get("overhead_pct", 0.0) or 0.0)
    profit = (direct + overhead) * float(market.get("profit_pct", 0.0) or 0.0)
    contingency = (direct + overhead + profit) * float(
        market.get("contingency_pct", 0.0) or 0.0
    )
    subtotal = direct + overhead + profit + contingency

    tax = market.get("tax")
    tax_amt = 0.0
    if tax and not tax.get("included_in_rates", False):
        tax_amt = subtotal * float(tax.get("pct", 0.0) or 0.0)
    total = subtotal + tax_amt

    result: dict[str, Any] = {
        "market_key": market_key,
        "market": market["label"],
        "currency": market["currency"],
        "symbol": market["symbol"],
        "decimals": int(market.get("decimals", 2)),
        "region_group": market.get("region_group"),
        "unit_system": market.get("unit_system", "metric"),
        "rates_status": market["rates_status"],
        "rates_as_of": market.get("rates_as_of"),
        "source_note": market.get("source_note"),
        "lines": lines,
        "direct": direct,
        "overhead": overhead,
        "profit": profit,
        "contingency": contingency,
        "subtotal": subtotal,
        "tax_name": tax.get("name") if tax else None,
        "tax": tax_amt,
        "total": total,
        "unpriced_count": sum(1 for line in lines if line.amount is None),
        "banner": (
            "INDICATIVE ESTIMATE using placeholder rates. Not for tendering."
            if market["rates_status"] == "placeholder"
            else (
                f"Indicative estimate, {market['label']} rates as of "
                f"{market.get('rates_as_of')}"
            )
        ),
    }

    display_currency = (display_currency or "").strip().upper() or None
    if display_currency and display_currency != market["currency"]:
        rate = (fx or {}).get((market["currency"], display_currency))
        if rate is None:
            result["display_warning"] = (
                f"No FX rate for {market['currency']}->{display_currency}"
            )
        else:
            result["display_currency"] = display_currency
            result["display_total"] = total * float(rate)
            result["fx_rate"] = float(rate)
    return result


__all__ = [
    "BoqItem",
    "PricedLine",
    "GRADE_MAP",
    "get_market",
    "load_markets",
    "map_grade",
    "market_catalog",
    "price_boq",
    "price_line",
]
