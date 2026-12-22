"""Testes unitários da rotina diária de Skill Points, Anti-Carry v4 e deltas da comunidade BR."""

from __future__ import annotations

import unittest

from anti_carry import ANTI_CARRY_VERSION
from community_deltas import (
    _collect_combined_anticarry_inputs,
    _select_pids_needing_history_fetch,
    build_community_deltas_payload,
    build_radar_relic_stats_export,
    compute_player_mode_elos_and_sp,
    extract_history_anticarry_bundle,
    select_dormant_candidate_players,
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
        self.assertEqual(elos, {"1v1": 1500, "2v2": 1400, "4v4": 1200})
        self.assertEqual(sp, 2120)

    def test_select_target_community_players_filters_window_veteranos_and_smurfs(self) -> None:
        now_ts = 1_800_000_000
        comm = {
            "players": {
                "100": {"profile_id": 100, "steam_id": "76561198000000100", "last_match_date": now_ts - 86400},
                "200": {"profile_id": 200, "steam_id": "76561198000000200", "last_match_date": now_ts - 86400},
                "1297821": {"profile_id": 1297821, "steam_id": "76561198000000999", "last_match_date": now_ts - 86400},
            },
            "dormant_players": {
                "300": {"profile_id": 300, "steam_id": "76561198000000300", "last_match_date": now_ts - 35 * 86400},
                "400": {"profile_id": 400, "steam_id": "76561198000000400", "last_match_date": now_ts - 90 * 86400},
            },
        }
        targets = select_target_community_players(comm, now_ts=now_ts, lookback_days=45, exclude_pids={200})
        self.assertEqual([t["profile_id"] for t in targets], [100, 300])

    def test_select_dormant_candidate_players_captures_all_potential_calibrated(self) -> None:
        comm = {
            "players": {
                "50": {"profile_id": 50, "steam_id": "76561198000000050", "max_elo": 0, "total_matches": 2},
            },
            "dormant_players": {
                "100": {"profile_id": 100, "steam_id": "76561198000000100", "max_elo": 1200, "total_matches": 0},
                "200": {"profile_id": 200, "steam_id": "76561198000000200", "max_elo": 0, "total_matches": 15},
                "300": {"profile_id": 300, "steam_id": "76561198000000300", "max_elo": 0, "total_matches": 3},
                "400": {"profile_id": 400, "steam_id": "76561198000000400", "max_elo": 0, "total_matches": 0},
                "1297821": {"profile_id": 1297821, "steam_id": "76561198000000999", "max_elo": 1800, "total_matches": 50},
            },
        }
        # 400 já estava rastreado; 300 não tem potencial; 1297821 é smurf
        targets = select_dormant_candidate_players(comm, exclude_pids=set(), existing_pids={400})
        self.assertEqual([t["profile_id"] for t in targets], [50, 100, 200, 400])

    def test_build_radar_relic_stats_export_schema(self) -> None:
        exp = build_radar_relic_stats_export(
            {
                100: {
                    "profile_id": 100,
                    "current_alias": "TestBR",
                    "steam_id": "76561198000000100",
                    "country": "br",
                    "level": 50,
                    "max_elo": 1400,
                    "total_wins": 12,
                    "total_losses": 8,
                    "last_match_date": 1_800_000_000,
                    "modes": {"1v1_american": {"mode": "1v1", "faction": "american", "elo": 1400, "wins": 12, "losses": 8, "rank": 250, "regionrank": 10, "streak": 3}},
                    "inactive_modes": {"2v2_german": {"mode": "2v2", "faction": "german", "elo": 1200, "wins": 5, "losses": 5, "rank": -1, "regionrank": -1, "streak": -2}},
                }
            },
            [100],
            now_ts=1_800_000_100,
        )
        self.assertEqual(exp["count"], 1)
        self.assertEqual(exp["players"]["100"]["total_wins"], 12)
        self.assertEqual(exp["players"]["100"]["alias"], "TestBR")
        q_act = exp["players"]["100"]["modes"]["1v1_american"]
        q_inact = exp["players"]["100"]["inactive_modes"]["2v2_german"]
        self.assertEqual(q_act["rank"], 250)
        self.assertNotIn("regionrank", q_act)
        self.assertNotIn("streak", q_act)
        self.assertNotIn("rank", q_inact)
        self.assertNotIn("regionrank", q_inact)
        self.assertNotIn("streak", q_inact)

    def test_build_community_deltas_payload_v4_rotation_and_migration_guard(self) -> None:
        day1_ts = 1_797_827_600  # 2026-12-21 BRT
        day2_ts = day1_ts + 86400  # 2026-12-22 BRT
        day2_later = day2_ts + 3600

        # Legado sem anti_carry_version -> migração reseta delta para 0 (sem seta vermelha artificial)
        legacy_doc = {
            "updated_at": day1_ts,
            "date_brt": "2026-12-21",
            "baseline_updated_at": day1_ts,
            "baseline_date_brt": "2026-12-21",
            "by_profile_id": {
                "100": [1800, 1800, 0, 1100, 1400, 0, 0],
                "999999": [1500, 1500, 0, 1250, 0, 0, 0],  # legado ausente deve ser descartado
            },
        }
        migrated = build_community_deltas_payload(
            existing_doc=legacy_doc,
            fresh_stats={
                100: {
                    "skill_points": 1650.5,
                    "raw_skill_points": 1800.0,
                    "carry_mult": 0.85,
                    "carry_risk": 0.68,
                    "carry_sp_delta": -149.5,
                    "carry_2v2_share": 62.5,
                    "avg_ally_elo_gap": 135.2,
                    "mode_max_elos": {"1v1": 1100, "2v2": 1400},
                    "mode_effective_elos": {"1v1": 1100.0, "2v2": 1300.3},
                }
            },
            now_ts=day2_ts,
            team_n_by_pid={100: 14},
            inactive_pids={300},
        )
        self.assertEqual(migrated["anti_carry_version"], ANTI_CARRY_VERSION)
        self.assertEqual(migrated["anti_carry_adjusted_count"], 1)
        self.assertEqual(migrated["telemetry_covered_count"], 1)
        self.assertNotIn("999999", migrated["by_profile_id"])
        row100 = migrated["by_profile_id"]["100"]
        self.assertEqual(len(row100), 17)
        self.assertEqual(row100[0], 1650.5)
        self.assertEqual(row100[1], 1650.5)
        self.assertEqual(row100[2], 0)
        self.assertEqual(row100[7], 1800)
        self.assertEqual(row100[8], 0.85)
        self.assertEqual(row100[10], -149.5)
        self.assertEqual(row100[15], 135.2)
        self.assertEqual(row100[16], 14)

        # Dia seguinte (já com v4) -> calcula delta real
        day3_ts = day2_ts + 86400
        d3 = build_community_deltas_payload(
            existing_doc=migrated,
            fresh_stats={
                100: {
                    "skill_points": 1675.5,
                    "raw_skill_points": 1825.0,
                    "carry_mult": 0.85,
                    "carry_risk": 0.68,
                    "carry_sp_delta": -149.5,
                    "carry_2v2_share": 62.5,
                    "avg_ally_elo_gap": 135.2,
                    "mode_max_elos": {"1v1": 1100, "2v2": 1417},
                    "mode_effective_elos": {"1v1": 1100.0, "2v2": 1317.0},
                },
                300: (1400, {"1v1": 1200}),
            },
            now_ts=day3_ts,
            team_n_by_pid={100: 14, 300: 0},
            inactive_pids={300},
        )
        self.assertEqual(d3["baseline_date_brt"], migrated["date_brt"])
        self.assertEqual(d3["by_profile_id"]["100"][2], 25)
        self.assertIsNone(d3["by_profile_id"]["300"][15])
        self.assertEqual(d3["inactive_tracked"], 1)
        self.assertEqual(d3["active_tracked"], 1)

        # Segunda execução no mesmo dia preserva a base BRT e entradas ausentes
        d3_b = build_community_deltas_payload(
            existing_doc=d3,
            fresh_stats={100: (1685.5, {"1v1": 1100, "2v2": 1423})},
            now_ts=day2_later + 86400,
            team_n_by_pid={100: 14},
            inactive_pids={300},
        )
        self.assertEqual(d3_b["baseline_date_brt"], migrated["date_brt"])
        self.assertEqual(d3_b["by_profile_id"]["100"][2], 35)
        self.assertIn("300", d3_b["by_profile_id"])

        # Ranking geral Todos BR: primeira coleta inicializa baseline igual (zero seta falsa) e gira no dia seguinte
        r_day1 = build_community_deltas_payload(
            existing_doc=d3_b,
            fresh_stats={100: (1685.5, {"1v1": 1100, "2v2": 1423})},
            now_ts=day3_ts,
            team_n_by_pid={100: 14},
            inactive_pids=set(),
            all_br_active_ranks={100: 61, 200: 60},
        )
        self.assertEqual(r_day1["all_br_rank_by_pid"], {"100": 61, "200": 60})
        self.assertEqual(r_day1["all_br_rank_baseline_by_pid"], {"100": 61, "200": 60})

        r_day2 = build_community_deltas_payload(
            existing_doc=r_day1,
            fresh_stats={100: (1700.0, {"1v1": 1120, "2v2": 1423})},
            now_ts=day3_ts + 86400,
            team_n_by_pid={100: 14},
            inactive_pids=set(),
            all_br_active_ranks={100: 59, 200: 60},
        )
        self.assertEqual(r_day2["all_br_rank_by_pid"], {"100": 59, "200": 60})
        self.assertEqual(r_day2["all_br_rank_baseline_by_pid"], {"100": 61, "200": 60})
        self.assertEqual(r_day2["rank_baseline_date_brt"], r_day1["date_brt"])

        # Reexecução no mesmo dia preserva a baseline de rank
        r_day2_same = build_community_deltas_payload(
            existing_doc=r_day2,
            fresh_stats={100: (1705.0, {"1v1": 1125, "2v2": 1423})},
            now_ts=day3_ts + 86400 + 3600,
            team_n_by_pid={100: 14},
            inactive_pids=set(),
            all_br_active_ranks={100: 58, 200: 60},
        )
        self.assertEqual(r_day2_same["all_br_rank_by_pid"], {"100": 58, "200": 60})
        self.assertEqual(r_day2_same["all_br_rank_baseline_by_pid"], {"100": 61, "200": 60})

    def test_extract_history_anticarry_bundle_and_incremental_selection(self) -> None:
        match_2v2 = {
            "id": 9001,
            "matchtype_id": 2,
            "completiontime": 1_800_000_000,
            "matchhistorymember": [
                {"profile_id": 100, "oldrating": 1150},
                {"profile_id": 200, "oldrating": 1500},
                {"profile_id": 300, "oldrating": 1300},
                {"profile_id": 400, "oldrating": 1320},
            ],
            "matchhistoryreportresults": [
                {
                    "profile_id": 100,
                    "teamid": 0,
                    "race_id": 129494,
                    "resulttype": 1,
                    "counters": '{"gt":1200,"totalcmds":1400,"dmgdone":12000,"ekills":40,"edeaths":35,"pcap":6,"plost":4}',
                },
                {
                    "profile_id": 200,
                    "teamid": 0,
                    "race_id": 203852,
                    "resulttype": 1,
                    "counters": '{"gt":1200,"totalcmds":2200,"dmgdone":28000,"ekills":90,"edeaths":20,"pcap":9,"plost":2}',
                },
                {
                    "profile_id": 300,
                    "teamid": 1,
                    "race_id": 137123,
                    "resulttype": 0,
                    "counters": '{"gt":1200,"totalcmds":1500,"dmgdone":15000,"ekills":50,"edeaths":65,"pcap":4,"plost":7}',
                },
                {
                    "profile_id": 400,
                    "teamid": 1,
                    "race_id": 198437,
                    "resulttype": 0,
                    "counters": '{"gt":1200,"totalcmds":1500,"dmgdone":15000,"ekills":50,"edeaths":65,"pcap":4,"plost":7}',
                },
            ],
        }
        t_rows, p_2v2, p_adj, _ = extract_history_anticarry_bundle([match_2v2], 100)
        self.assertEqual(len(t_rows), 1)
        self.assertEqual(t_rows[0][1], "2v2")
        self.assertGreater(t_rows[0][2], 300.0)  # ally_elo_gap = +350
        self.assertEqual(t_rows[0][5], 1)  # carried_match = 1
        self.assertEqual(p_2v2, [[9001, 100, 200, 1]])
        self.assertEqual(p_adj["200"], 1480.0)

        # Inativo já em cache com mesmo lmd não precisa re-fetch; ativo stale ou lmd novo precisa
        now_ts = 1_800_000_000
        active_cutoff = now_ts - 45 * 86400
        to_fetch = _select_pids_needing_history_fetch(
            [10, 20, 30, 40],
            {
                10: {"last_match_date": now_ts - 100 * 86400},  # inativo sem cache
                20: {"last_match_date": now_ts - 100 * 86400},  # inativo já em cache
                30: {"last_match_date": now_ts - 2 * 86400},    # ativo com lmd novo
                40: {"last_match_date": now_ts - 5 * 86400},    # ativo ok
            },
            {
                "20": {"lmd": now_ts - 100 * 86400, "fetched_at": now_ts - 60 * 86400, "team_rows": []},
                "30": {"lmd": now_ts - 10 * 86400, "fetched_at": now_ts - 86400, "team_rows": []},
                "40": {"lmd": now_ts - 5 * 86400, "fetched_at": now_ts - 86400, "team_rows": []},
            },
            now_ts=now_ts,
            active_cutoff_ts=active_cutoff,
        )
        self.assertEqual(to_fetch, [10, 30])

        # Combinação deduplica match_id
        rows, pairs, _, _ = _collect_combined_anticarry_inputs(
            db_combat_rows=[{"match_id": 9001, "profile_id": 100, "mode": "2v2", "ally_elo_gap": 350.0, "dmg_vs_ally": 0.43, "kills_vs_ally": 0.44, "carried_match": 1, "my_elo": 1150.0, "completion_ts": 1_800_000_000}],
            db_pairs_2v2=[(9001, 100, 200, 1)],
            cache_by_pid={"100": {"team_rows": t_rows, "pairs_2v2": p_2v2, "peer_adj": p_adj, "peer_1v1": {}}},
            all_target_pids={100},
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(pairs), 1)


if __name__ == "__main__":
    unittest.main()
