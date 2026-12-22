"""Testes unitários da sincronização diária de Times 3v3, 4v4 e Corrida BR 1v1."""

from __future__ import annotations

import unittest

from daily_modes_sync import (
    _apply_team_daily_deltas,
    _apply_team_match,
    _build_corrida_export,
    _promote_backfill_if_complete,
    _race_season_phase,
    build_arranged_teams_export,
    compute_corrida_1v1_snapshot,
    extract_daily_modes_from_matches,
    update_history_30d,
)


class TestDailyModesSync(unittest.TestCase):
    def test_extract_daily_modes_1v1_3v3_and_filters_smurfs_foreign(self) -> None:
        br_meta = {
            1: {"profile_id": 1, "steam_id": "76561198000000001", "alias": "BR1", "country": "br", "is_veterano": True},
            2: {"profile_id": 2, "steam_id": "76561198000000002", "alias": "BR2", "country": "br", "is_veterano": False},
            3: {"profile_id": 3, "steam_id": "76561198000000003", "alias": "BR3", "country": "br", "is_veterano": False},
        }
        smurfs = {99}
        confirmed_foreign = {88}

        m_1v1_ok = {
            "id": 1001,
            "matchtype_id": 20,
            "platform": "steam",
            "completiontime": 1_800_000_000,
            "mapname": "semois_2p",
            "matchhistoryreportresults": [
                {"profile_id": 1, "resulttype": 1},
                {"profile_id": 2, "resulttype": 0},
            ],
        }
        m_1v1_smurf = {
            "id": 1002,
            "matchtype_id": 20,
            "platform": "steam",
            "completiontime": 1_800_000_000,
            "matchhistoryreportresults": [
                {"profile_id": 1, "resulttype": 1},
                {"profile_id": 99, "resulttype": 0},
            ],
        }
        m_3v3_mixed_ok = {
            "id": 2001,
            "matchtype_id": 3,
            "platform": "steam",
            "completiontime": 1_800_000_100,
            "matchhistorymember": [
                {"profile_id": 1, "oldrating": 1400},
                {"profile_id": 2, "oldrating": 1350},
                {"profile_id": 77, "oldrating": 1300},
            ],
            "profiles": [{"profile_id": 77, "alias": "Gringo", "country": "us", "name": "/steam/76561198000000077"}],
            "matchhistoryreportresults": [
                {"profile_id": 1, "teamid": 0, "race_id": 129494, "resulttype": 1},
                {"profile_id": 2, "teamid": 0, "race_id": 203852, "resulttype": 1},
                {"profile_id": 77, "teamid": 0, "race_id": 129494, "resulttype": 1},
                {"profile_id": 10, "teamid": 1, "race_id": 137123, "resulttype": 0},
                {"profile_id": 11, "teamid": 1, "race_id": 198437, "resulttype": 0},
                {"profile_id": 12, "teamid": 1, "race_id": 137123, "resulttype": 0},
            ],
        }

        ev3, ev4, r1 = extract_daily_modes_from_matches(
            [m_1v1_ok, m_1v1_smurf, m_3v3_mixed_ok],
            br_meta=br_meta,
            smurf_pids=smurfs,
            confirmed_foreign_pids=confirmed_foreign,
            min_team_ts_3v3=1_799_000_000,
            min_team_ts_4v4=1_799_000_000,
        )
        self.assertEqual(len(r1), 1)
        self.assertEqual(r1[0]["match_id"], 1001)
        self.assertEqual(r1[0]["br_winners"], [1])
        self.assertEqual(r1[0]["br_losers"], [2])
        self.assertEqual(len(ev4), 0)
        self.assertEqual(len(ev3), 1)
        self.assertEqual(ev3[0]["pair_key"], "1_2_77")
        self.assertEqual(ev3[0]["side"], "allies")
        self.assertEqual(ev3[0]["avg_member_elo"], 1350.0)

        # Estrangeiro minoritário exige >= 11 jogos (10 não entra, 11 entra!)
        st: dict[str, dict] = {}
        now_ts = 1_800_050_000
        for i in range(10):
            _apply_team_match(
                st,
                pair_key="1_2_77",
                side="allies",
                members=ev3[0]["members"],
                won=(i % 2 == 0),
                avg_member_elo=1350.0,
                completion_ts=now_ts - 1000 + i,
            )
        out10 = build_arranged_teams_export(st, mode="3v3", br_meta=br_meta, smurf_pids=smurfs, confirmed_foreign_pids=confirmed_foreign, now_ts=now_ts)
        self.assertEqual(out10["total_teams"], 0)

        _apply_team_match(
            st,
            pair_key="1_2_77",
            side="allies",
            members=ev3[0]["members"],
            won=True,
            avg_member_elo=1410.0,
            completion_ts=now_ts - 10,
        )
        out11 = build_arranged_teams_export(st, mode="3v3", br_meta=br_meta, smurf_pids=smurfs, confirmed_foreign_pids=confirmed_foreign, now_ts=now_ts)
        self.assertEqual(out11["total_teams"], 1)
        self.assertEqual(out11["foreign_mixed_teams_count"], 1)
        self.assertEqual(out11["teams"][0]["total"], 11)
        self.assertEqual(out11["teams"][0]["allies_elo"], 1355)

        # Deduplicação na exportação da Corrida 1v1
        corr = _build_corrida_export(
            {"season_year": 2027, "phase": "preseason", "matches": [{"match_id": 1001, "mode": "1v1", "completed_at": 1_800_000_000, "sources": ["relic"]}]},
            r1,
            scanned_profiles=100,
            now_ts=now_ts,
        )
        self.assertEqual(corr["total_matches"], 1)
        self.assertEqual(corr["source"], "official_json")

    def test_corrida_smurf_purge_phase_and_daily_deltas(self) -> None:
        base_ts = 1_797_800_000  # 2026-12-20 (preseason)
        next_day_ts = base_ts + 86400
        same_day_ts = next_day_ts + 3600
        matches = [
            {"match_id": 5001, "mode": "1v1", "completed_at": 1_797_000_000, "br_winners": [1], "br_losers": [2], "matchtype_id": 20, "sources": ["coh3stats"]},
            {"match_id": 5002, "mode": "1v1", "completed_at": 1_797_000_100, "br_winners": [1], "br_losers": [99], "matchtype_id": 20, "sources": ["coh3stats"]},
        ]
        sp_map = {1: 1600.0, 2: 1400.0}
        active = {1, 2}
        day1 = _build_corrida_export(
            {"season_year": 2027, "phase": "preseason", "matches": matches},
            [],
            scanned_profiles=50,
            now_ts=base_ts,
            smurf_pids={99},
            confirmed_foreign_pids=set(),
            sp_by_pid=sp_map,
            active_pids=active,
        )
        self.assertEqual(day1["total_matches"], 1)  # 5002 com smurf 99 purgada!
        self.assertEqual(day1["phase"], "preseason")
        self.assertIn("1", day1["standings_snapshot"])
        self.assertNotIn("delta_baseline_by_pid", day1)

        day2 = _build_corrida_export(
            day1,
            [{"match_id": 5003, "mode": "1v1", "completed_at": 1_797_005_000, "br_winners": [1], "br_losers": [2], "matchtype_id": 20, "sources": ["coh3stats"]}],
            scanned_profiles=50,
            now_ts=next_day_ts,
            smurf_pids={99},
            sp_by_pid=sp_map,
            active_pids=active,
        )
        self.assertEqual(day2["total_matches"], 2)
        self.assertIn("delta_baseline_by_pid", day2)
        self.assertGreater(day2["standings_snapshot"]["1"][0], day2["delta_baseline_by_pid"]["1"][0])

        # Reexecução no mesmo dia BRT preserva a base anterior!
        day2_rerun = _build_corrida_export(
            day2,
            [],
            scanned_profiles=50,
            now_ts=same_day_ts,
            smurf_pids={99},
            sp_by_pid=sp_map,
            active_pids=active,
        )
        self.assertEqual(day2_rerun["delta_baseline_date_brt"], day2["delta_baseline_date_brt"])
        self.assertEqual(day2_rerun["delta_baseline_by_pid"]["1"], day2["delta_baseline_by_pid"]["1"])
        self.assertEqual(_race_season_phase(1_798_772_400), "official")

        # Deltas diários de Times 3v3/4v4 (rollover BRT + idempotência no mesmo dia)
        prev_team_doc = {
            "updated_at": base_ts,
            "teams": [{"pair_key": "1_2_3", "avg_elo": 1300.0, "br_rank": 2}],
        }
        curr_team_doc = {
            "updated_at": next_day_ts,
            "teams": [{"pair_key": "1_2_3", "avg_elo": 1322.5, "br_rank": 1}],
        }
        _apply_team_daily_deltas(curr_team_doc, prev_team_doc, next_day_ts)
        self.assertEqual(curr_team_doc["teams"][0]["elo_delta"], 22.5)
        self.assertEqual(curr_team_doc["teams"][0]["rank_delta"], 1)
        rerun_team_doc = {
            "updated_at": same_day_ts,
            "teams": [{"pair_key": "1_2_3", "avg_elo": 1325.0, "br_rank": 1}],
        }
        _apply_team_daily_deltas(rerun_team_doc, curr_team_doc, same_day_ts)
        self.assertEqual(rerun_team_doc["teams"][0]["prev_avg_elo"], 1300.0)
        self.assertEqual(rerun_team_doc["teams"][0]["elo_delta"], 25.0)

        snap = compute_corrida_1v1_snapshot(
            day2["matches"],
            phase="preseason",
            sp_by_pid=sp_map,
            active_pids=active,
            now_ts=next_day_ts,
        )
        self.assertEqual(snap["1"][2], 2)

    def test_update_history_30d_rolling_and_backfill_promotion(self) -> None:
        base_ts = 1_797_800_000  # 2026-12-20 BRT
        h = None
        for i in range(35):
            h = update_history_30d(
                h,
                sp_by_pid={1: 1500.0 + i},
                race_snapshot={"1": [300.0 + i * 2, 1, 10 + i, 6, 4]},
                now_ts=base_ts + i * 86400,
                max_days=30,
            )
        assert h is not None
        self.assertEqual(len(h["dates"]), 30)
        self.assertEqual(len(h["sp"]["1"]), 30)
        self.assertEqual(h["sp"]["1"][-1], [29, 1534])
        self.assertEqual(h["race"]["1"][-1], [29, 368])

        bf = {"floor_reached": True, "promoted": False, "max_day_ts": 1_800_000_000, "teams_3v3": {"1_2_3": {"total": 20}}, "teams_4v4": {}}
        ds: dict = {"teams_3v3": {}, "teams_4v4": {}}
        self.assertTrue(_promote_backfill_if_complete(bf, ds))
        self.assertTrue(ds["exact_history"])
        self.assertEqual(ds["teams_3v3"]["1_2_3"]["total"], 20)
        self.assertFalse(_promote_backfill_if_complete(bf, ds))


if __name__ == "__main__":
    unittest.main()
