"""Daily-cached FX for display conversion only.

The BOQ is always priced in the market's own currency.  FX is used only to
show an optional converted total, so a missing network or a missing currency
must never fail an estimate.

Frankfurter (ECB reference rates, no API key) supplies INR/GBP/USD.  Gulf
currencies are not published there, so approximate USD pegs are used as a
display-only fallback.  The cache lives in the system temp directory so a
read-only deployment (Vercel) can still run.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

TTL = 24 * 3600
CURRENCIES = ["INR", "GBP", "USD", "AED", "SAR", "QAR", "OMR", "BHD", "KWD"]
FETCH_CURRENCIES = ("INR", "GBP")

# Approximate USD pegs / reference levels for display only.  They are merged
# with the fetched rates (fetched values win) so Gulf display conversions work.
FALLBACK_USD_RATES = {
    "USD": 1.0,
    "AED": 3.6725,
    "SAR": 3.75,
    "QAR": 3.64,
    "OMR": 0.3845,
    "BHD": 0.376,
    "KWD": 0.307,
}

_DEFAULT_CACHE = Path(tempfile.gettempdir()) / "construction-ai-fx-cache.json"
CACHE = Path(os.environ.get("CAE_FX_CACHE", str(_DEFAULT_CACHE)))


def _read_cache(cache: Path) -> dict | None:
    try:
        if not cache.exists():
            return None
        data = json.loads(cache.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("usd_rates"), dict) and data["usd_rates"]:
            return data
    except Exception as exc:  # a corrupt cache is not fatal
        logger.debug("Could not read FX cache %s: %s", cache, exc)
    return None


def _write_cache(cache: Path, usd_rates: dict[str, float], date: str) -> None:
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps(
                {
                    "fetched_at": time.time(),
                    "date": date,
                    "usd_rates": usd_rates,
                }
            ),
            encoding="utf-8",
        )
    except Exception as exc:  # read-only deployments still get this call's rates
        logger.debug("Could not write FX cache %s: %s", cache, exc)


def _fetch_usd_rates(timeout: int = 10) -> tuple[dict[str, float], str]:
    url = "https://api.frankfurter.app/latest?from=USD&to=" + ",".join(FETCH_CURRENCIES)
    with urllib.request.urlopen(url, timeout=timeout) as response:
        payload = json.load(response)
    rates = dict(FALLBACK_USD_RATES)
    for code, value in (payload.get("rates") or {}).items():
        try:
            rates[str(code).upper()] = float(value)
        except (TypeError, ValueError):
            continue
    rates["USD"] = 1.0
    return rates, str(payload.get("date") or "")


def get_fx(cache_path: str | Path | None = None, timeout: int = 10) -> dict:
    """Return ``{(from, to): rate}`` pairs, using the daily cache when fresh.

    On a network failure the last cache is reused if possible; otherwise the
    built-in Gulf pegs are returned.  Callers convert only when the requested
    pair exists, so an incomplete result simply means "no display total".
    """
    cache = Path(cache_path) if cache_path else CACHE
    cached = _read_cache(cache)
    if cached and time.time() - float(cached.get("fetched_at", 0)) < TTL:
        return _pairs(cached["usd_rates"], str(cached.get("date") or ""))

    try:
        rates, date = _fetch_usd_rates(timeout=timeout)
        _write_cache(cache, rates, date)
        return _pairs(rates, date)
    except Exception as exc:
        logger.warning("Could not fetch FX rates: %s", exc)
        if cached:
            return _pairs(cached["usd_rates"], str(cached.get("date") or ""))
        return _pairs(dict(FALLBACK_USD_RATES), "fallback")


def _pairs(usd_rates: dict, date: str) -> dict:
    """Cross rates via USD.  ``date`` is accepted for call-site compatibility."""
    del date
    out: dict[tuple[str, str], float] = {}
    for a, ra in usd_rates.items():
        try:
            ra = float(ra)
        except (TypeError, ValueError):
            continue
        if ra <= 0:
            continue
        for b, rb in usd_rates.items():
            try:
                rb = float(rb)
            except (TypeError, ValueError):
                continue
            if a != b and rb > 0:
                out[(str(a), str(b))] = rb / ra
    return out


__all__ = ["CACHE", "CURRENCIES", "FALLBACK_USD_RATES", "TTL", "get_fx"]
