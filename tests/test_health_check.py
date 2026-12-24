"""Testes unitários do monitor diário (health_check.py)."""

from __future__ import annotations

import unittest

from health_check import EXPECTED_JSON_CHECKS, evaluate_json_health


class TestHealthCheck(unittest.TestCase):
    def test_evaluate_json_health_fresh_stale_and_iso(self) -> None:
        now_ts = 1_800_000_000
        ok = evaluate_json_health(
            "ranking_unificado_br.json",
            {"updated_at": now_ts - 3600},
            ts_field="updated_at",
            max_age_hours=36.0,
            now_ts=now_ts,
        )
        self.assertTrue(ok["ok"])
        self.assertAlmostEqual(ok["age_hours"], 1.0, places=1)

        stale = evaluate_json_health(
            "times_arranjados_3v3_br.json",
            {"updated_at": now_ts - 40 * 3600},
            ts_field="updated_at",
            max_age_hours=36.0,
            now_ts=now_ts,
        )
        self.assertFalse(stale["ok"])

        iso_ok = evaluate_json_health(
            "campeoes_battlegroups_br.json",
            {"generated_at": "2027-01-15T06:00:00+00:00"},
            ts_field="generated_at",
            max_age_hours=36.0,
            now_ts=1_800_000_000,
        )
        self.assertTrue(iso_ok["ok"])

        missing = evaluate_json_health(
            "foo.json",
            {},
            ts_field="updated_at",
            max_age_hours=36.0,
            now_ts=now_ts,
        )
        self.assertFalse(missing["ok"])
        self.assertGreaterEqual(len(EXPECTED_JSON_CHECKS), 12)
        checks_by_name = {name: ts_field for name, _, ts_field in EXPECTED_JSON_CHECKS}
        self.assertEqual(checks_by_name.get("boletim_diario_br.json"), "generated_at")
        self.assertEqual(checks_by_name.get("campeoes_battlegroups_br.json"), "generated_at")


if __name__ == "__main__":
    unittest.main()
