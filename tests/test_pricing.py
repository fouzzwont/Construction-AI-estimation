"""Tests for the JSON rate-market pricing layer."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.pricing import (  # noqa: E402
    BoqItem,
    load_markets,
    map_grade,
    price_boq,
)
from src.pricing_adapter import apply_pricing  # noqa: E402


ITEMS = [
    BoqItem("CONC_STRUCT", "RCC footings & columns", 42.5, "m3", "M25"),
    BoqItem("REBAR_FIX", "Reinforcement", 3.8, "tonne", "Fe500"),
    BoqItem("BLOCKWORK_200", "200mm blockwork", 310.0, "m2"),
    BoqItem("TILING", "Floor tiling", 120.0, "m2"),  # intentionally has no rate
]


class MarketLoadingTests(unittest.TestCase):
    def test_json_markets_load_and_schema_is_skipped(self):
        markets = load_markets()
        self.assertIn("uk_london", markets)
        self.assertIn("uae_dubai", markets)
        self.assertNotIn("schema", markets)
        self.assertEqual(markets["uk_london"]["currency"], "GBP")
        self.assertEqual(markets["uae_dubai"]["currency"], "AED")

    def test_unknown_market_raises_clear_error(self):
        with self.assertRaisesRegex(KeyError, "Unknown rate market"):
            price_boq([], "not_a_market")


class GradeMappingTests(unittest.TestCase):
    def test_concrete_and_rebar_mapping(self):
        self.assertEqual(map_grade("CONC_STRUCT", "M25", "uk"), ("C20/25", None))
        self.assertEqual(map_grade("CONC_STRUCT", "M30", "gulf"), ("C30", None))
        self.assertEqual(map_grade("REBAR_FIX", "Fe500", "uk"), ("B500B", None))

    def test_india_grade_is_unchanged(self):
        self.assertEqual(map_grade("CONC_STRUCT", "M25", "india"), ("M25", None))

    def test_unmapped_grade_falls_back_with_warning(self):
        grade, warning = map_grade("CONC_STRUCT", "M99", "uk")
        self.assertEqual(grade, "M99")
        self.assertIn("No grade mapping", warning)


class PricingTests(unittest.TestCase):
    def test_uk_totals_and_unpriced_line(self):
        result = price_boq(ITEMS, "uk_london")
        self.assertEqual(result["currency"], "GBP")
        self.assertEqual(result["symbol"], "£")
        self.assertEqual(result["unpriced_count"], 1)
        self.assertAlmostEqual(result["direct"], 30975.0, places=2)
        self.assertAlmostEqual(result["overhead"], 3717.0, places=2)
        self.assertAlmostEqual(result["profit"], 2775.36, places=2)
        self.assertAlmostEqual(result["contingency"], 1873.368, places=2)
        self.assertAlmostEqual(result["tax"], 7868.1456, places=2)
        self.assertAlmostEqual(result["total"], 47208.8736, places=2)
        self.assertIn("placeholder", result["banner"].lower())

    def test_uae_totals(self):
        result = price_boq(ITEMS, "uae_dubai")
        self.assertEqual(result["currency"], "AED")
        self.assertEqual(result["symbol"], "AED ")
        self.assertAlmostEqual(result["direct"], 57760.0, places=2)
        self.assertAlmostEqual(result["overhead"], 5776.0, places=2)
        self.assertAlmostEqual(result["profit"], 6353.6, places=2)
        self.assertAlmostEqual(result["contingency"], 3494.48, places=2)
        self.assertAlmostEqual(result["tax"], 3669.204, places=2)
        self.assertAlmostEqual(result["total"], 77053.284, places=2)

    def test_unit_mismatch_is_unpriced_with_warning(self):
        item = BoqItem("CONC_STRUCT", "Concrete", 1.0, "m2", "M25")
        result = price_boq([item], "uk_london")
        line = result["lines"][0]
        self.assertIsNone(line.amount)
        self.assertTrue(any("Unit mismatch" in w for w in line.warnings))

    def test_steel_tonne_alias_is_accepted(self):
        item = BoqItem("REBAR_FIX", "Steel", 1.0, "t", "Fe500")
        result = price_boq([item], "uk_london")
        self.assertIsNotNone(result["lines"][0].amount)
        self.assertEqual(result["unpriced_count"], 0)

    def test_fx_display_conversion(self):
        fx = {("GBP", "USD"): 1.27, ("AED", "USD"): 0.2723}
        uk = price_boq(ITEMS, "uk_london", display_currency="USD", fx=fx)
        self.assertEqual(uk["display_currency"], "USD")
        self.assertAlmostEqual(uk["display_total"], uk["total"] * 1.27, places=2)
        uae = price_boq(ITEMS, "uae_dubai", display_currency="USD", fx=fx)
        self.assertEqual(uae["display_currency"], "USD")
        self.assertAlmostEqual(uae["display_total"], uae["total"] * 0.2723, places=2)

    def test_missing_fx_rate_warns_without_failing(self):
        result = price_boq(ITEMS, "uk_london", display_currency="USD", fx={})
        self.assertNotIn("display_total", result)
        self.assertIn("No FX rate", result["display_warning"])
        self.assertGreater(result["total"], 0)


class AdapterTests(unittest.TestCase):
    @staticmethod
    def _result(market: str = "uk_london") -> SimpleNamespace:
        return SimpleNamespace(
            market=market,
            market_label=market,
            currency_symbol="₹",
            currency_code="INR",
            currency_decimals=0,
            quantities={
                "concrete_m3": 42.5,
                "steel_t": 3.8,
                "formwork_m2": 100.0,
                "masonry_m2": 310.0,
                "masonry_m3": 71.3,
            },
            concrete_grade="M25",
            steel_grade="Fe500",
            wall_thickness_mm=230.0,
            boq=[],
            totals={},
            grand_total=0.0,
            assumptions=["Rates: legacy"],
            warnings=[],
            rates_status="configured",
            rates_as_of=None,
            banner="",
            pricing={},
            display_currency=None,
            display_total=None,
            fx_rate=None,
        )

    def test_json_market_replaces_boq_and_totals(self):
        result = self._result()
        apply_pricing(result)
        self.assertEqual(result.market, "uk_london")
        self.assertEqual(result.market_label, "UK - London")
        self.assertEqual(result.currency_symbol, "£")
        self.assertEqual(result.currency_code, "GBP")
        self.assertEqual(result.currency_decimals, 2)
        self.assertGreater(result.grand_total, 0)
        self.assertIn("Overhead", result.totals)
        self.assertIn("VAT", result.totals)
        self.assertEqual(len(result.boq), 4)
        self.assertTrue(any("placeholder" in w.lower() for w in result.warnings))
        self.assertFalse(any(note.startswith("Rates: legacy") for note in result.assumptions))

    def test_legacy_market_keeps_boq_and_adds_display_total(self):
        result = self._result("gcc")
        result.grand_total = 1000.0
        result.boq = [{"category": "Concrete", "rate": 1, "amount": 1000}]
        with patch("src.pricing_adapter.get_fx", return_value={("INR", "USD"): 0.012}):
            apply_pricing(result, display_currency="usd")
        self.assertEqual(result.currency_symbol, "₹")
        self.assertEqual(result.display_currency, "USD")
        self.assertAlmostEqual(result.display_total, 12.0, places=2)
        self.assertEqual(result.boq[0]["amount"], 1000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
