"""Testes unitários da sincronização diária de Times 3v3, 4v4 e Corrida BR 1v1."""

from __future__ import annotations

import unittest

from daily_modes_sync import (
    _apply_team_match,
    _build_corrida_export,
    build_arranged_teams_export,
    extract_daily_modes_from_matches,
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


if __name__ == "__main__":
    unittest.main()
