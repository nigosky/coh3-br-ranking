#!/usr/bin/env python3
"""Pipeline diário de Insights da Comunidade BR (COH3 Stats Open Data).

Gera em uma única varredura (últimos 14 dias):
  - community_insights_br.json:
      * wanted: Carrasco dos BRs, Freguês dos BRs, Em Chamas (Hot Streak) e Caçador de Gigantes
      * meta_br: Termômetro Aliados x Eixo, winrate por facção e mapas mais jogados por BRs
      * records: Mural de Recordes da Comunidade BR (ELO por modo, WR%, defesas BG, volume)
      * by_player: Carrascos, Fregueses, Criptonita (facção/mapa), Mapa Favorito, Melhor Parceiro e H2H BR
  - battlegroup_lineage_br.json:
      * Histórico acumulado semanal dos 28 Cinturões de Battlegroup
"""

from __future__ import annotations

import json
import logging
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from anti_carry import KNOWN_SMURF_PIDS
from arranged_teams import (
    ALLIES_RACE_IDS,
    AXIS_RACE_IDS,
    Coh3StatsOpenDataClient,
    _normalize_unix_seconds,
)
from comebacks import _fetch_remote_br_community
from relic_ranking import _brt_date_str
from roster import CORE_BR_ROSTER, is_excluded_suspected_foreign_pid
from security import atomic_write_text, configure_secure_logging, strip_unsafe_chars

logger = logging.getLogger("community_insights")

AUTOMATCH_PVP_TYPES = frozenset({1, 2, 3, 4, 20, 21, 22, 23})
RACE_ID_TO_FACTION = {
    129494: "american",
    137123: "german",
    197345: "british",
    198437: "dak",
    203852: "british",
}
WINDOW_DAYS = 14
INSIGHTS_FILENAME = "community_insights_br.json"
LINEAGE_FILENAME = "battlegroup_lineage_br.json"


def _load_json_safe(path: Path) -> dict[str, Any]:
    try:
        if path.exists() and not path.is_symlink():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def _clean_map_name(raw_map: str) -> str:
    s = strip_unsafe_chars(str(raw_map or "")).strip()
    if not s:
        return ""
    # Remove sufixos comuns tipo _2p, _4p, _6p, _8p e formata legível
    for suf in ("_2p", "_4p", "_6p", "_8p", "_1v1", "_2v2", "_3v3", "_4v4"):
        if s.lower().endswith(suf):
            s = s[: -len(suf)]
            break
    return s.replace("_", " ").strip().title()[:48]


def _build_br_roster_maps() -> tuple[set[int], set[int], dict[int, str]]:
    br_pids: set[int] = set()
    vet_pids: set[int] = set()
    alias_by_pid: dict[int, str] = {}

    for row in CORE_BR_ROSTER:
        pid = int(row.get("profile_id", 0) or 0)
        if pid <= 0 or pid in KNOWN_SMURF_PIDS or is_excluded_suspected_foreign_pid(pid):
            continue
        br_pids.add(pid)
        vet_pids.add(pid)
        al = strip_unsafe_chars(str(row.get("original_alias") or row.get("alias") or "")).strip()
        if al:
            alias_by_pid[pid] = al[:48]

    try:
        comm = _fetch_remote_br_community()
        players_raw = comm.get("players") if isinstance(comm, dict) else []
        if isinstance(players_raw, dict):
            players_iter = players_raw.values()
        elif isinstance(players_raw, list):
            players_iter = players_raw
        else:
            players_iter = []
        for row in players_iter:
            if not isinstance(row, dict):
                continue
            pid = int(row.get("profile_id", 0) or 0)
            if pid <= 0 or pid in KNOWN_SMURF_PIDS or is_excluded_suspected_foreign_pid(pid):
                continue
            br_pids.add(pid)
            if pid not in alias_by_pid:
                al = strip_unsafe_chars(str(row.get("alias") or "")).strip()
                if al:
                    alias_by_pid[pid] = al[:48]
    except Exception as exc:
        logger.warning("Falha ao buscar br_community remoto (usando roster local): %s", exc)

    return br_pids, vet_pids, alias_by_pid


def _extract_records(base_dir: Path, br_pids: set[int]) -> dict[str, Any]:
    uni = _load_json_safe(base_dir / "ranking_unificado_br.json")
    bgs = _load_json_safe(base_dir / "campeoes_battlegroups_br.json")

    max_elo_by_mode: dict[str, dict[str, Any]] = {}
    best_wr: dict[str, Any] | None = None
    most_matches: dict[str, Any] | None = None

    for row in uni.get("rankings") or []:
        if not isinstance(row, dict):
            continue
        pid = int(row.get("profile_id", 0) or 0)
        if pid <= 0 or pid in KNOWN_SMURF_PIDS or row.get("is_smurf"):
            continue
        if br_pids and pid not in br_pids:
            continue
        alias = strip_unsafe_chars(str(row.get("alias") or "")).strip()[:48]
        total = int(row.get("total", 0) or 0)
        ratio = float(row.get("ratio", 0) or 0)
        is_inactive = bool(row.get("is_inactive"))

        mode_elos = row.get("mode_max_elos") or {}
        if isinstance(mode_elos, dict):
            for mode in ("1v1", "2v2", "3v3", "4v4"):
                val = float(mode_elos.get(mode) or 0)
                if val > 0:
                    prev = max_elo_by_mode.get(mode)
                    if not prev or val > prev["elo"]:
                        max_elo_by_mode[mode] = {
                            "profile_id": pid,
                            "alias": alias,
                            "elo": round(val),
                        }

        if not is_inactive and total >= 50:
            if not best_wr or ratio > best_wr["win_rate"] or (
                ratio == best_wr["win_rate"] and total > best_wr["total"]
            ):
                best_wr = {
                    "profile_id": pid,
                    "alias": alias,
                    "win_rate": round(ratio, 1),
                    "total": total,
                }

        if total > 0:
            if not most_matches or total > most_matches["total"]:
                most_matches = {
                    "profile_id": pid,
                    "alias": alias,
                    "total": total,
                }

    most_bg_defenses: dict[str, Any] | None = None
    for ch in bgs.get("champions") or []:
        if not isinstance(ch, dict):
            continue
        champ = ch.get("champion")
        if not isinstance(champ, dict):
            continue
        streak = int(ch.get("streak_weeks", 0) or 0)
        if streak > 0:
            if not most_bg_defenses or streak > most_bg_defenses["streak_weeks"]:
                most_bg_defenses = {
                    "profile_id": int(champ.get("profile_id", 0) or 0),
                    "alias": strip_unsafe_chars(str(champ.get("alias") or ""))[:48],
                    "battlegroup": strip_unsafe_chars(str(ch.get("short_name") or ""))[:48],
                    "streak_weeks": streak,
                }

    return {
        "max_elo_by_mode": max_elo_by_mode,
        "best_win_rate": best_wr,
        "most_bg_defenses": most_bg_defenses,
        "most_matches": most_matches,
    }


def _update_battlegroup_lineage(base_dir: Path, date_brt: str, now_ts: int) -> None:
    bgs = _load_json_safe(base_dir / "campeoes_battlegroups_br.json")
    champions = bgs.get("champions") or []
    if not champions:
        return

    lineage_path = base_dir / LINEAGE_FILENAME
    doc = _load_json_safe(lineage_path)
    by_slug: dict[str, list[dict[str, Any]]] = doc.get("by_slug") if isinstance(doc.get("by_slug"), dict) else {}

    # Chave semanal ISO (YYYY-Www) para registrar 1 marco por semana por Battlegroup
    iso_year, iso_week, _ = datetime.now(timezone.utc).isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    for ch in champions:
        if not isinstance(ch, dict):
            continue
        slug = str(ch.get("icon_slug") or "").strip()
        champ = ch.get("champion")
        if not slug or not isinstance(champ, dict):
            continue
        entry = {
            "week": week_key,
            "date_brt": date_brt,
            "profile_id": int(champ.get("profile_id", 0) or 0),
            "alias": strip_unsafe_chars(str(champ.get("alias") or ""))[:48],
            "score": round(float(champ.get("score", 0) or 0), 1),
            "streak_weeks": int(ch.get("streak_weeks", 1) or 1),
            "is_new": ch.get("belt_status") == "new",
        }
        hist = list(by_slug.get(slug) or [])
        if hist and hist[-1].get("week") == week_key:
            hist[-1] = entry
        else:
            hist.append(entry)
        by_slug[slug] = hist[-52:]

    payload = {
        "updated_at": int(now_ts),
        "date_brt": date_brt,
        "by_slug": by_slug,
    }
    atomic_write_text(lineage_path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def build_community_insights(base_dir: Path, window_days: int = WINDOW_DAYS) -> dict[str, Any]:
    now_ts = int(time.time())
    date_brt = _brt_date_str(now_ts)
    br_pids, vet_pids, alias_by_pid = _build_br_roster_maps()

    client = Coh3StatsOpenDataClient(min_interval_sec=0.05, timeout_sec=35.0)
    today_utc = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    # Acumuladores globais da comunidade BR
    seen_match_ids: set[int] = set()
    allies_wins = 0
    axis_wins = 0
    faction_wl: dict[str, list[int]] = {
        "american": [0, 0],
        "british": [0, 0],
        "german": [0, 0],
        "dak": [0, 0],
    }
    map_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [games, allies_wins]

    # Foreign opponents vs BRs: opp_pid -> { alias, country, wins_vs_br, losses_vs_br }
    foreign_vs_br: dict[int, dict[str, Any]] = {}
    # BR giant slayer wins (+80 ELO opponent)
    giant_wins: dict[int, int] = defaultdict(int)
    # BR chronological results for active win streak: pid -> list[(ts, won)]
    br_results_chrono: dict[int, list[tuple[int, bool]]] = defaultdict(list)

    # Per-player personal stats
    # pid -> opp_pid -> [br_wins, br_losses]
    player_vs_opp: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    opp_meta: dict[int, tuple[str, str]] = {}  # pid -> (alias, country)
    # pid -> enemy_faction -> [wins, losses]
    player_vs_fac: dict[int, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    # pid -> map_name -> [wins, losses]
    player_on_map: dict[int, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    # pid -> teammate_pid -> [wins, losses]
    player_with_mate: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))

    for offset in range(1, window_days + 1):
        day_dt = today_utc - timedelta(days=offset)
        day_ts = int(day_dt.timestamp())
        try:
            matches = client.fetch_day_matches(day_ts, retries=2)
        except Exception as exc:
            logger.warning("Falha ao baixar dump do dia %s: %s", day_dt.strftime("%Y-%m-%d"), exc)
            continue

        for m in matches:
            if not isinstance(m, dict):
                continue
            mtype = int(m.get("matchtype_id", 0) or 0)
            if mtype not in AUTOMATCH_PVP_TYPES:
                continue
            mid = int(m.get("id", 0) or 0)
            if mid <= 0 or mid in seen_match_ids:
                continue

            reps = m.get("matchhistoryreportresults")
            if not isinstance(reps, list) or len(reps) < 2:
                continue

            # Checa se há pelo menos 1 BR na partida
            has_br = False
            for r in reps:
                if isinstance(r, dict) and int(r.get("profile_id", 0) or 0) in br_pids:
                    has_br = True
                    break
            if not has_br:
                continue

            seen_match_ids.add(mid)
            comp_ts = _normalize_unix_seconds(m.get("completiontime"))
            map_name = _clean_map_name(str(m.get("mapname") or ""))

            # Mapeia nomes/países dos participantes
            prof_info: dict[int, tuple[str, str]] = {}
            for pr in m.get("profiles") or []:
                if not isinstance(pr, dict):
                    continue
                ppid = int(pr.get("profile_id", 0) or 0)
                if ppid > 0:
                    al = strip_unsafe_chars(str(pr.get("alias") or "")).strip()[:48]
                    cc = strip_unsafe_chars(str(pr.get("country") or "")).strip().lower()[:4]
                    prof_info[ppid] = (al, cc)
                    if al:
                        opp_meta[ppid] = (al, cc)
                        if ppid in br_pids and ppid not in alias_by_pid:
                            alias_by_pid[ppid] = al

            winners: list[dict[str, Any]] = []
            losers: list[dict[str, Any]] = []
            allies_won_match = False
            axis_won_match = False

            for r in reps:
                if not isinstance(r, dict):
                    continue
                pid = int(r.get("profile_id", 0) or 0)
                if pid <= 0 or pid in KNOWN_SMURF_PIDS:
                    continue
                rtype = int(r.get("resulttype", 0) or 0)
                if rtype not in (0, 1):
                    continue
                race_id = int(r.get("race_id", 0) or 0)
                fac = RACE_ID_TO_FACTION.get(race_id, "")
                old_elo = int(r.get("oldrating", 0) or 0)
                won = rtype == 1
                item = {"pid": pid, "won": won, "fac": fac, "race_id": race_id, "elo": old_elo}
                if won:
                    winners.append(item)
                    if race_id in ALLIES_RACE_IDS:
                        allies_won_match = True
                    elif race_id in AXIS_RACE_IDS:
                        axis_won_match = True
                else:
                    losers.append(item)

            if not winners or not losers:
                continue

            if allies_won_match:
                allies_wins += 1
            elif axis_won_match:
                axis_wins += 1

            if map_name:
                map_stats[map_name][0] += 1
                if allies_won_match:
                    map_stats[map_name][1] += 1

            all_players = winners + losers
            avg_win_elo = sum(x["elo"] for x in winners if x["elo"] > 0) / max(1, sum(1 for x in winners if x["elo"] > 0))
            avg_lose_elo = sum(x["elo"] for x in losers if x["elo"] > 0) / max(1, sum(1 for x in losers if x["elo"] > 0))

            for pl in all_players:
                pid = pl["pid"]
                if pid not in br_pids:
                    continue
                won = pl["won"]
                fac = pl["fac"]
                if fac in faction_wl:
                    faction_wl[fac][0 if won else 1] += 1
                if map_name:
                    player_on_map[pid][map_name][0 if won else 1] += 1

                br_results_chrono[pid].append((comp_ts, won))

                opponents = losers if won else winners
                teammates = [x for x in (winners if won else losers) if x["pid"] != pid]

                if won and pl["elo"] > 0:
                    opp_avg = avg_lose_elo if won else avg_win_elo
                    if opp_avg - pl["elo"] >= 80:
                        giant_wins[pid] += 1

                for opp in opponents:
                    opid = opp["pid"]
                    player_vs_opp[pid][opid][0 if won else 1] += 1
                    if opp["fac"]:
                        player_vs_fac[pid][opp["fac"]][0 if won else 1] += 1
                    if opid not in br_pids:
                        frec = foreign_vs_br.get(opid)
                        if frec is None:
                            al, cc = prof_info.get(opid) or opp_meta.get(opid) or ("", "")
                            frec = {
                                "profile_id": opid,
                                "alias": al or f"#{opid}",
                                "country": cc,
                                "wins_vs_br": 0,
                                "losses_vs_br": 0,
                            }
                            foreign_vs_br[opid] = frec
                        if won:
                            frec["losses_vs_br"] += 1
                        else:
                            frec["wins_vs_br"] += 1

                for mate in teammates:
                    player_with_mate[pid][mate["pid"]][0 if won else 1] += 1

    # --- 1. WANTED (Mural Procura-se) ---
    carrasco_br = None
    fregues_br = None
    for frec in foreign_vs_br.values():
        tot = frec["wins_vs_br"] + frec["losses_vs_br"]
        if tot < 4:
            continue
        wr_vs_br = round((frec["wins_vs_br"] * 100.0) / tot, 1)
        cand = {
            "profile_id": frec["profile_id"],
            "alias": frec["alias"],
            "country": frec["country"],
            "wins_vs_br": frec["wins_vs_br"],
            "losses_vs_br": frec["losses_vs_br"],
            "wr_vs_br": wr_vs_br,
        }
        if wr_vs_br >= 55.0:
            if not carrasco_br or (cand["wins_vs_br"], cand["wr_vs_br"]) > (
                carrasco_br["wins_vs_br"],
                carrasco_br["wr_vs_br"],
            ):
                carrasco_br = cand
        if wr_vs_br <= 45.0:
            if not fregues_br or (cand["losses_vs_br"], -cand["wr_vs_br"]) > (
                fregues_br["losses_vs_br"],
                -fregues_br["wr_vs_br"],
            ):
                fregues_br = cand

    hot_streak_br = None
    for pid, res_list in br_results_chrono.items():
        res_list.sort(key=lambda x: x[0], reverse=True)
        streak = 0
        for _, won in res_list:
            if won:
                streak += 1
            else:
                break
        if streak >= 3:
            if not hot_streak_br or streak > hot_streak_br["streak"]:
                hot_streak_br = {
                    "profile_id": pid,
                    "alias": alias_by_pid.get(pid, f"#{pid}"),
                    "streak": streak,
                }

    giant_slayer_br = None
    for pid, gw in giant_wins.items():
        if gw >= 2:
            if not giant_slayer_br or gw > giant_slayer_br["upset_wins"]:
                giant_slayer_br = {
                    "profile_id": pid,
                    "alias": alias_by_pid.get(pid, f"#{pid}"),
                    "upset_wins": gw,
                }

    # --- 2. META BR ---
    total_side_games = allies_wins + axis_wins
    allies_wr = round((allies_wins * 100.0) / total_side_games, 1) if total_side_games > 0 else 50.0
    axis_wr = round(100.0 - allies_wr, 1) if total_side_games > 0 else 50.0

    factions_out: dict[str, dict[str, Any]] = {}
    for fk, (w, l) in faction_wl.items():
        t = w + l
        factions_out[fk] = {
            "wins": w,
            "losses": l,
            "wr": round((w * 100.0) / t, 1) if t > 0 else 0.0,
        }

    top_maps = [
        {
            "map_name": mname,
            "games": vals[0],
            "allies_wr": round((vals[1] * 100.0) / vals[0], 1) if vals[0] > 0 else 50.0,
        }
        for mname, vals in sorted(map_stats.items(), key=lambda kv: -kv[1][0])[:8]
    ]

    # --- 3. BY_PLAYER (Carrascos, Fregueses, Criptonitas, Melhor Parceiro, H2H BR) ---
    by_player: dict[str, dict[str, Any]] = {}
    for pid, opp_map in player_vs_opp.items():
        total_p_games = len(br_results_chrono.get(pid) or [])
        if total_p_games < 3 and pid not in vet_pids:
            continue

        carrascos_list = []
        fregueses_list = []
        h2h_br: dict[str, list[int]] = {}

        for opid, (w, l) in opp_map.items():
            if opid in br_pids:
                h2h_br[str(opid)] = [w, l]
            if w + l < 2:
                continue
            al, cc = opp_meta.get(opid) or (alias_by_pid.get(opid, f"#{opid}"), "br" if opid in br_pids else "")
            entry = {
                "profile_id": opid,
                "alias": al or f"#{opid}",
                "country": cc or ("br" if opid in br_pids else ""),
                "wins": w,
                "losses": l,
                "is_br": opid in br_pids,
            }
            if l > w:
                carrascos_list.append(entry)
            elif w > l:
                fregueses_list.append(entry)

        carrascos_list.sort(key=lambda x: (-x["losses"], x["wins"]))
        fregueses_list.sort(key=lambda x: (-x["wins"], x["losses"]))

        krypto_fac = None
        for fk, (w, l) in player_vs_fac.get(pid, {}).items():
            t = w + l
            if t < 3:
                continue
            wr = round((w * 100.0) / t, 1)
            if not krypto_fac or (wr, -t) < (krypto_fac["wr"], -krypto_fac["total"]):
                krypto_fac = {"faction": fk, "wins": w, "losses": l, "wr": wr, "total": t}

        krypto_map = None
        fav_map = None
        for mname, (w, l) in player_on_map.get(pid, {}).items():
            t = w + l
            if t < 2:
                continue
            wr = round((w * 100.0) / t, 1)
            if not krypto_map or (wr, -t) < (krypto_map["wr"], -krypto_map["total"]):
                krypto_map = {"map_name": mname, "wins": w, "losses": l, "wr": wr, "total": t}
            if not fav_map or (wr, t) > (fav_map["wr"], fav_map["total"]):
                fav_map = {"map_name": mname, "wins": w, "losses": l, "wr": wr, "total": t}

        best_partner = None
        for mpid, (w, l) in player_with_mate.get(pid, {}).items():
            t = w + l
            if t < 2:
                continue
            wr = round((w * 100.0) / t, 1)
            al, cc = opp_meta.get(mpid) or (alias_by_pid.get(mpid, f"#{mpid}"), "br" if mpid in br_pids else "")
            if not best_partner or (wr, t) > (best_partner["wr"], best_partner["total"]):
                best_partner = {
                    "profile_id": mpid,
                    "alias": al or f"#{mpid}",
                    "country": cc or ("br" if mpid in br_pids else ""),
                    "wins": w,
                    "losses": l,
                    "wr": wr,
                    "total": t,
                    "is_br": mpid in br_pids,
                }

        p_obj: dict[str, Any] = {
            "games_14d": total_p_games,
            "carrascos": carrascos_list[:3],
            "fregueses": fregueses_list[:3],
        }
        if krypto_fac:
            p_obj["kryptonite_faction"] = {k: v for k, v in krypto_fac.items() if k != "total"}
        if krypto_map:
            p_obj["kryptonite_map"] = {k: v for k, v in krypto_map.items() if k != "total"}
        if fav_map and (not krypto_map or fav_map["map_name"] != krypto_map["map_name"]):
            p_obj["favorite_map"] = {k: v for k, v in fav_map.items() if k != "total"}
        if best_partner:
            p_obj["best_partner"] = {k: v for k, v in best_partner.items() if k != "total"}
        if h2h_br:
            p_obj["h2h_br"] = h2h_br

        by_player[str(pid)] = p_obj

    records = _extract_records(base_dir, br_pids)
    _update_battlegroup_lineage(base_dir, date_brt, now_ts)

    payload = {
        "updated_at": now_ts,
        "date_brt": date_brt,
        "window_days": window_days,
        "matches_analyzed": len(seen_match_ids),
        "wanted": {
            "carrasco_br": carrasco_br,
            "fregues_br": fregues_br,
            "hot_streak_br": hot_streak_br,
            "giant_slayer_br": giant_slayer_br,
        },
        "meta_br": {
            "allies_wr": allies_wr,
            "axis_wr": axis_wr,
            "total_games": total_side_games,
            "factions": factions_out,
            "top_maps": top_maps,
        },
        "records": records,
        "by_player": by_player,
    }
    atomic_write_text(
        base_dir / INSIGHTS_FILENAME,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    )
    return payload


def main() -> int:
    configure_secure_logging()
    base_dir = Path(__file__).resolve().parent
    doc = build_community_insights(base_dir)
    logger.info(
        "community_insights_br.json gerado: %d partidas, %d jogadores BR, allies_wr=%.1f%%.",
        doc["matches_analyzed"],
        len(doc["by_player"]),
        doc["meta_br"]["allies_wr"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
