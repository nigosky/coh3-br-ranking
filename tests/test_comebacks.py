"""Testes unitários do rastreador diário de retornos ao ranking (comebacks.py)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from comebacks import COMEBACK_BADGE_DAYS, INACTIVE_CUTOFF_DAYS, sync_ranking_comebacks


class TestRankingComebacks(unittest.TestCase):
    def _write_json(self, path: Path, payload: dict) -> None:
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_inactive_yesterday_returns_today_and_expires_after_window(self) -> None:
        day = 86400
        t0 = 1_797_000_000

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)

            # Dia 1: Jogador 100 está inativo há 35 dias (>30d); Jogador 200 está ativo
            self._write_json(
                base / "ranking_unificado_br.json",
                {
                    "updated_at": t0,
                    "rankings": [
                        {
                            "profile_id": 100,
                            "last_match_date": t0 - 35 * day,
                            "inactive_fallback": True,
                        },
                        {
                            "profile_id": 200,
                            "last_match_date": t0 - 2 * day,
                            "inactive_fallback": False,
                        },
                    ],
                },
            )
            rc = sync_ranking_comebacks(base, now_ts=t0, fetch_remote=False)
            self.assertEqual(rc, 0)
            out1 = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(out1["total_returning"], 0)
            self.assertEqual(out1["by_profile_id"], {})

            # Dia 2: Jogador 100 volta a jogar! Deve aparecer imediatamente com days_away=35
            t1 = t0 + day
            return_match_ts = t1 - 3600
            self._write_json(
                base / "ranking_unificado_br.json",
                {
                    "updated_at": t1,
                    "rankings": [
                        {
                            "profile_id": 100,
                            "last_match_date": return_match_ts,
                            "inactive_fallback": False,
                        },
                        {
                            "profile_id": 200,
                            "last_match_date": t1 - 1800,
                            "inactive_fallback": False,
                        },
                    ],
                },
            )
            rc = sync_ranking_comebacks(base, now_ts=t1, fetch_remote=False)
            self.assertEqual(rc, 0)
            out2 = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(out2["total_returning"], 1)
            self.assertIn("100", out2["by_profile_id"])
            self.assertNotIn("200", out2["by_profile_id"])
            self.assertEqual(out2["by_profile_id"]["100"]["returned_at"], return_match_ts)
            self.assertEqual(out2["by_profile_id"]["100"]["prev_last_match_date"], t0 - 35 * day)
            self.assertGreaterEqual(out2["by_profile_id"]["100"]["days_away"], INACTIVE_CUTOFF_DAYS)

            # Dia 5: Jogador 100 joga novamente — returned_at original NÃO deve resetar!
            t2 = t1 + 3 * day
            self._write_json(
                base / "ranking_unificado_br.json",
                {
                    "updated_at": t2,
                    "rankings": [
                        {
                            "profile_id": 100,
                            "last_match_date": t2 - 600,
                            "inactive_fallback": False,
                        },
                        {
                            "profile_id": 200,
                            "last_match_date": t2 - 600,
                            "inactive_fallback": False,
                        },
                    ],
                },
            )
            rc = sync_ranking_comebacks(base, now_ts=t2, fetch_remote=False)
            self.assertEqual(rc, 0)
            out3 = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(out3["by_profile_id"]["100"]["returned_at"], return_match_ts)

            # Dia 17 (>14 dias após retorno): selo expira automaticamente
            t3 = return_match_ts + (COMEBACK_BADGE_DAYS + 1) * day
            self._write_json(
                base / "ranking_unificado_br.json",
                {
                    "updated_at": t3,
                    "rankings": [
                        {
                            "profile_id": 100,
                            "last_match_date": t3 - 600,
                            "inactive_fallback": False,
                        },
                        {
                            "profile_id": 200,
                            "last_match_date": t3 - 600,
                            "inactive_fallback": False,
                        },
                    ],
                },
            )
            rc = sync_ranking_comebacks(base, now_ts=t3, fetch_remote=False)
            self.assertEqual(rc, 0)
            out4 = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(out4["total_returning"], 0)
            self.assertEqual(out4["by_profile_id"], {})

    def test_community_non_veterano_comeback_and_seed_bootstrap(self) -> None:
        day = 86400
        t0 = 1_797_100_000

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Seed inicial em ranking_comebacks_br.json com DB vazio (cold start)
            self._write_json(
                base / "ranking_comebacks_br.json",
                {
                    "updated_at": t0,
                    "cutoff_days": INACTIVE_CUTOFF_DAYS,
                    "badge_window_days": COMEBACK_BADGE_DAYS,
                    "total_returning": 1,
                    "by_profile_id": {
                        "555": {
                            "returned_at": t0 - 2 * day,
                            "prev_last_match_date": t0 - 90 * day,
                            "days_away": 88,
                        }
                    },
                },
            )
            comm_day1 = {
                "updated_at": t0,
                "players": {
                    "555": {"profile_id": 555, "last_match_date": t0 - 2 * day},
                },
                "dormant_players": {
                    "777": {"profile_id": 777, "last_match_date": t0 - 60 * day},
                },
            }
            rc = sync_ranking_comebacks(
                base, now_ts=t0, fetch_remote=False, remote_community=comm_day1
            )
            self.assertEqual(rc, 0)
            out1 = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(list(out1["by_profile_id"].keys()), ["555"])

            # Dia seguinte: 777 (não-veterano do Radar) volta a jogar após 61 dias fora
            t1 = t0 + day
            comm_day2 = {
                "updated_at": t1,
                "players": {
                    "555": {"profile_id": 555, "last_match_date": t0 - 2 * day},
                    "777": {"profile_id": 777, "last_match_date": t1 - 900},
                },
                "dormant_players": {},
            }
            rc = sync_ranking_comebacks(
                base, now_ts=t1, fetch_remote=False, remote_community=comm_day2
            )
            self.assertEqual(rc, 0)
            out2 = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(out2["by_profile_id"].keys()), ["555", "777"])
            self.assertGreaterEqual(out2["by_profile_id"]["777"]["days_away"], 60)

    def test_preserves_community_comebacks_when_remote_fetch_fails(self) -> None:
        day = 86400
        t0 = 1_797_200_000

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self._write_json(
                base / "ranking_unificado_br.json",
                {
                    "updated_at": t0,
                    "rankings": [
                        {"profile_id": 21206, "last_match_date": t0 - 35 * day, "inactive_fallback": True},
                    ],
                },
            )
            comm_day1 = {
                "updated_at": t0,
                "players": {},
                "dormant_players": {
                    "940269": {"profile_id": 940269, "last_match_date": t0 - 99 * day},
                },
            }
            self.assertEqual(
                sync_ranking_comebacks(base, now_ts=t0, fetch_remote=False, remote_community=comm_day1),
                0,
            )

            # Dia 2: ambos voltam a jogar (1 Veterano local + 1 da comunidade remota)
            t1 = t0 + day
            self._write_json(
                base / "ranking_unificado_br.json",
                {
                    "updated_at": t1,
                    "rankings": [
                        {"profile_id": 21206, "last_match_date": t1 - 600, "inactive_fallback": False},
                    ],
                },
            )
            comm_day2 = {
                "updated_at": t1,
                "players": {
                    "940269": {"profile_id": 940269, "last_match_date": t1 - 600},
                },
                "dormant_players": {},
            }
            self.assertEqual(
                sync_ranking_comebacks(base, now_ts=t1, fetch_remote=False, remote_community=comm_day2),
                0,
            )
            out_ok = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(out_ok["by_profile_id"].keys()), ["21206", "940269"])

            # Dia 3: br_community.json falha ao baixar — retorno da comunidade (940269) DEVE ser preservado!
            t2 = t1 + day
            self._write_json(
                base / "ranking_unificado_br.json",
                {
                    "updated_at": t2,
                    "rankings": [
                        {"profile_id": 21206, "last_match_date": t2 - 600, "inactive_fallback": False},
                    ],
                },
            )
            with patch("comebacks._fetch_remote_br_community", side_effect=OSError("network timeout")):
                self.assertEqual(sync_ranking_comebacks(base, now_ts=t2, fetch_remote=True), 0)

            out_preserved = json.loads((base / "ranking_comebacks_br.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(out_preserved["by_profile_id"].keys()), ["21206", "940269"])


if __name__ == "__main__":
    unittest.main()
