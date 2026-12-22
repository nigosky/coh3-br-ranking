"""Testes unitários da rotina diária de deltas de Skill Points da comunidade BR."""

from __future__ import annotations

import unittest

from community_deltas import (
    build_community_deltas_payload,
    compute_player_mode_elos_and_sp,
    select_target_community_players,
)


class TestCommunityDeltas(unittest.TestCase):
    def test_compute_player_mode_elos_and_sp_matches_official_formula(self) -> None:
        player = {
            "modes": {
                "1v1_american": {"mode": "1v1", "elo": 1500, "wins": 6, "losses": 5},
                "2v2_german": {"mode": "2v2", "elo": 1400, "wins": 10, "losses": 10},
                "3v3_british": {"mode": "3v3", "elo": 1800, "wins": 4, "losses": 3},  # < 10 jogos
            },
            "inactive_modes": {
                "4v4_dak": {"mode": "4v4", "elo": 1200, "wins": 8, "losses": 4},
            },
        }
        sp, elos = compute_player_mode_elos_and_sp(player)
        # 1v1: 1000 + 500*2.0 = 2000 (âncora)
        # 2v2: 1000 + 400*1.5 = 1600 -> bonus 0.15 * 600 = 90
        # 4v4: 1000 + 200*1.0 = 1200 -> bonus 0.15 * 200 = 30
        self.assertEqual(elos, {"1v1": 1500, "2v2": 1400, "4v4": 1200})
        self.assertEqual(sp, 2120)

    def test_select_target_community_players_filters_window_and_veteranos(self) -> None:
        now_ts = 1_800_000_000
        comm = {
            "players": {
                "100": {"profile_id": 100, "steam_id": "76561198000000100", "last_match_date": now_ts - 86400},
                "200": {"profile_id": 200, "steam_id": "76561198000000200", "last_match_date": now_ts - 86400},
            },
            "dormant_players": {
                "300": {"profile_id": 300, "steam_id": "76561198000000300", "last_match_date": now_ts - 35 * 86400},
                "400": {"profile_id": 400, "steam_id": "76561198000000400", "last_match_date": now_ts - 90 * 86400},
            },
        }
        targets = select_target_community_players(comm, now_ts=now_ts, lookback_days=45, exclude_pids={200})
        self.assertEqual([t["profile_id"] for t in targets], [100, 300])

    def test_build_community_deltas_payload_rotates_day_and_is_idempotent_same_day(self) -> None:
        day1_ts = 1_797_827_600  # 2026-12-21 BRT
        day2_ts = day1_ts + 86400  # 2026-12-22 BRT
        day2_later = day2_ts + 3600

        # Dia 1 (seed inicial)
        d1 = build_community_deltas_payload(
            existing_doc=None,
            fresh_stats={
                100: (1500, {"1v1": 1250}),
                200: (1800, {"2v2": 1500}),
            },
            now_ts=day1_ts,
        )
        self.assertEqual(d1["date_brt"], d1["baseline_date_brt"])
        self.assertEqual(d1["by_profile_id"]["100"], [1500, 1500, 0, 1250, 0, 0, 0])

        # Dia 2 (rotaciona base do Dia 1)
        d2 = build_community_deltas_payload(
            existing_doc=d1,
            fresh_stats={
                100: (1525, {"1v1": 1262}),
                200: (1780, {"2v2": 1490}),
                300: (1400, {"1v1": 1200}),
            },
            now_ts=day2_ts,
        )
        self.assertEqual(d2["baseline_date_brt"], d1["date_brt"])
        self.assertEqual(d2["by_profile_id"]["100"], [1525, 1500, 25, 1262, 0, 0, 0])
        self.assertEqual(d2["by_profile_id"]["200"], [1780, 1800, -20, 0, 1490, 0, 0])
        self.assertEqual(d2["by_profile_id"]["300"], [1400, 1400, 0, 1200, 0, 0, 0])

        # Segunda execução no Dia 2 preserva a base do Dia 1
        d2_b = build_community_deltas_payload(
            existing_doc=d2,
            fresh_stats={
                100: (1530, {"1v1": 1265}),
            },
            now_ts=day2_later,
        )
        self.assertEqual(d2_b["baseline_date_brt"], d1["date_brt"])
        self.assertEqual(d2_b["by_profile_id"]["100"], [1530, 1500, 30, 1265, 0, 0, 0])
        # Jogador ausente na varredura parcial é preservado
        self.assertEqual(d2_b["by_profile_id"]["200"][0], 1780)


if __name__ == "__main__":
    unittest.main()
