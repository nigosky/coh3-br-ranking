#!/usr/bin/env python3
"""Sincronização diária compartilhada (COH3 Stats Open Data) para 3v3, 4v4 e Corrida BR 1v1.

Lê cada dump diário pendente UMA única vez (baixo uso de memória/rede) e atualiza:
  - times_arranjados_3v3_br.json (BR ou até 1 estrangeiro minoritário >10 jogos, zero smurfs, ativo <=30d)
  - times_arranjados_4v4_br.json (mesmas regras oficiais do portal)
  - corrida_anual_br_2027.json    (confrontos Automatch 1v1 BR x BR, deduplicados por match_id)
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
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
from roster import (
    CORE_BR_ROSTER,
    MANUAL_OTHER_BR_ALIASES,
    extract_steam_id,
    is_excluded_suspected_foreign_pid,
)
from security import (
    atomic_write_text,
    configure_secure_logging,
    get_thread_no_redirect_https_opener,
    read_bounded_http_body,
    redact_secrets,
    strip_unsafe_chars,
    validate_https_endpoint,
)

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.daily_modes_sync")

TEAMS_3V3_FILENAME = "times_arranjados_3v3_br.json"
TEAMS_4V4_FILENAME = "times_arranjados_4v4_br.json"
CORRIDA_FILENAME = "corrida_anual_br_2027.json"
STATE_FILENAME = "daily_modes_state.json"

AUTOMATCH_1V1_TYPES: frozenset[int] = frozenset({1, 20})
AUTOMATCH_3V3_TYPES: frozenset[int] = frozenset({3, 22})
AUTOMATCH_4V4_TYPES: frozenset[int] = frozenset({4, 23})

INACTIVE_DAYS_CUTOFF = 30
MIN_GAMES_PER_SIDE = 3
MIN_TOTAL_GAMES_BR = 10
MIN_TOTAL_GAMES_WITH_FOREIGN = 11
MAX_FOREIGN_PLAYERS = 1
DEFAULT_BOOTSTRAP_LOOKBACK_DAYS = 14
MAX_APPLIED_MATCH_IDS = 10000
MAX_SCAN_SECONDS_DEFAULT = 480.0

ALLOWED_RADAR_HOSTS: frozenset[str] = frozenset({"raw.githubusercontent.com"})
SUSPECTED_FOREIGN_URL = (
    "https://raw.githubusercontent.com/nigosky/coh3-br-lobby-radar/main/suspected_foreign_br.json"
)
SUSPECTED_FOREIGN_PATH_RE = re.compile(
    r"^/nigosky/coh3-br-lobby-radar/main/suspected_foreign_br\.json$"
)
MAX_FOREIGN_JSON_BYTES = 2 * 1024 * 1024


def _race_side(race_id: int) -> str:
    if race_id in AXIS_RACE_IDS:
        return "axis"
    if race_id in ALLIES_RACE_IDS:
        return "allies"
    return ""


def _utc_midnight(ts: int) -> int:
    dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    return int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp())


def _fetch_remote_suspected_foreign() -> set[int]:
    try:
        validate_https_endpoint(
            SUSPECTED_FOREIGN_URL,
            ALLOWED_RADAR_HOSTS,
            path_prefix="/nigosky/",
            path_regex=SUSPECTED_FOREIGN_PATH_RE,
        )
        opener = get_thread_no_redirect_https_opener()
        req = urllib.request.Request(
            SUSPECTED_FOREIGN_URL,
            headers={"User-Agent": "CoH3-Brasil-Ranking/1.0", "Accept": "application/json"},
        )
        with opener.open(req, timeout=20) as resp:
            raw = read_bounded_http_body(resp, MAX_FOREIGN_JSON_BYTES)
        parsed = json.loads(raw.decode("utf-8-sig"))
        if isinstance(parsed, dict):
            return {
                int(x)
                for x in (parsed.get("confirmed_foreign_removed_pids") or [])
                if str(x).isdigit() and int(x) > 0
            }
    except Exception as exc:
        logger.warning("Falha ao baixar suspected_foreign_br.json: %s", redact_secrets(exc))
    return set()


def _load_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        return doc if isinstance(doc, dict) else None
    except Exception as exc:
        logger.warning("Falha ao ler %s: %s", path.name, redact_secrets(exc))
        return None


def _build_br_catalog(
    base_dir: Path,
    comm_doc: dict[str, Any] | None,
    confirmed_foreign_pids: set[int],
) -> tuple[dict[int, dict[str, Any]], set[int], set[int]]:
    """Retorna `(br_meta_by_pid, vet_pids, smurf_pids)` apenas com contas principais brasileiras."""
    smurf_pids: set[int] = set(KNOWN_SMURF_PIDS.keys())
    vet_pids: set[int] = set()
    br_meta: dict[int, dict[str, Any]] = {}

    def _register(pid: int, rec: dict[str, Any], *, is_vet: bool = False) -> None:
        if pid <= 0:
            return
        if rec.get("is_smurf") is True or str(rec.get("smurf_of") or "").strip():
            smurf_pids.add(pid)
            return
        if pid in smurf_pids:
            return
        if not is_vet and (pid in confirmed_foreign_pids or is_excluded_suspected_foreign_pid(pid)):
            return
        if is_vet:
            vet_pids.add(pid)
        existing = br_meta.get(pid)
        alias = strip_unsafe_chars(
            str(rec.get("current_alias") or rec.get("alias") or rec.get("original_alias") or "")
        )
        sid = extract_steam_id(rec.get("steam_id")) or ""
        country = str(rec.get("flag_country") or rec.get("country") or "br").strip().lower() or "br"
        if not re.fullmatch(r"[a-z]{2}", country):
            country = "br"
        if existing is None:
            br_meta[pid] = {
                "profile_id": pid,
                "steam_id": sid,
                "alias": alias or f"Player {pid}",
                "country": country,
                "is_veterano": is_vet,
            }
        else:
            if sid and not existing["steam_id"]:
                existing["steam_id"] = sid
            if alias and (not existing["alias"] or existing["alias"].startswith("Player ")):
                existing["alias"] = alias
            if is_vet:
                existing["is_veterano"] = True
            if country and country != "br" and existing["country"] == "br":
                existing["country"] = country

    for row in CORE_BR_ROSTER:
        _register(int(row.get("profile_id") or 0), row, is_vet=True)
    for row in MANUAL_OTHER_BR_ALIASES:
        _register(int(row.get("profile_id") or 0), row, is_vet=False)

    unified_doc = _load_json_safe(base_dir / "ranking_unificado_br.json")
    for row in (unified_doc or {}).get("rankings") or []:
        if isinstance(row, dict):
            _register(int(row.get("profile_id") or 0), row, is_vet=True)

    if isinstance(comm_doc, dict):
        for bucket_name in ("players", "dormant_players"):
            bucket = comm_doc.get(bucket_name)
            entries = (
                bucket.values()
                if isinstance(bucket, dict)
                else (bucket if isinstance(bucket, list) else [])
            )
            for row in entries:
                if not isinstance(row, dict):
                    continue
                try:
                    pid = int(row.get("profile_id") or 0)
                except (TypeError, ValueError):
                    continue
                _register(pid, row, is_vet=False)

    # Garante que nenhum smurf fique registrado
    for spid in smurf_pids:
        br_meta.pop(spid, None)

    return br_meta, vet_pids, smurf_pids


def _seed_team_state_from_doc(doc: dict[str, Any] | None) -> tuple[int, dict[str, dict[str, Any]]]:
    if not isinstance(doc, dict):
        return 0, {}
    seed_ts = int(doc.get("updated_at") or 0)
    state_teams: dict[str, dict[str, Any]] = {}
    for team in doc.get("teams") or []:
        if not isinstance(team, dict):
            continue
        pkey = str(team.get("pair_key") or "").strip()
        players = team.get("players")
        if not pkey or not isinstance(players, list) or not players:
            continue
        sides_list = [str(s).lower() for s in (team.get("sides") or []) if str(s).lower() in ("axis", "allies")]
        total = int(team.get("total") or 0)
        wins = int(team.get("wins") or 0)
        losses = int(team.get("losses") or 0)
        axis_elo = team.get("axis_elo")
        allies_elo = team.get("allies_elo")

        if "axis" in sides_list and "allies" in sides_list:
            axis_n = max(MIN_GAMES_PER_SIDE, total // 2)
            allies_n = max(MIN_GAMES_PER_SIDE, total - axis_n)
        elif "axis" in sides_list:
            axis_n = max(MIN_GAMES_PER_SIDE, total)
            allies_n = 0
        elif "allies" in sides_list:
            axis_n = 0
            allies_n = max(MIN_GAMES_PER_SIDE, total)
        else:
            axis_n = max(1, total // 2)
            allies_n = max(0, total - axis_n)

        a_val = float(axis_elo) if isinstance(axis_elo, (int, float)) and axis_elo > 0 else 0.0
        l_val = float(allies_elo) if isinstance(allies_elo, (int, float)) and allies_elo > 0 else 0.0

        state_teams[pkey] = {
            "players": [
                {
                    "profile_id": int(p["profile_id"]),
                    "steam_id": str(p.get("steam_id") or ""),
                    "alias": str(p.get("current_alias") or p.get("alias") or f"Player {p['profile_id']}"),
                    "country": str(p.get("country") or "br").lower(),
                    "is_foreign": bool(p.get("is_foreign")),
                    "is_veterano": bool(p.get("is_veterano")),
                }
                for p in players
                if isinstance(p, dict) and p.get("profile_id")
            ],
            "wins": wins,
            "losses": losses,
            "total": total,
            "streak": int(team.get("streak") or 0),
            "last_match_date": int(team.get("last_match_date") or 0),
            "axis_n": axis_n if a_val > 0 else 0,
            "axis_elo_sum": round(a_val * axis_n, 2) if a_val > 0 else 0.0,
            "allies_n": allies_n if l_val > 0 else 0,
            "allies_elo_sum": round(l_val * allies_n, 2) if l_val > 0 else 0.0,
        }
    return seed_ts, state_teams


def _apply_team_match(
    teams_state: dict[str, dict[str, Any]],
    *,
    pair_key: str,
    side: str,
    members: list[dict[str, Any]],
    won: bool,
    avg_member_elo: float,
    completion_ts: int,
) -> None:
    rec = teams_state.get(pair_key)
    if rec is None:
        rec = {
            "players": members,
            "wins": 0,
            "losses": 0,
            "total": 0,
            "streak": 0,
            "last_match_date": 0,
            "axis_n": 0,
            "axis_elo_sum": 0.0,
            "allies_n": 0,
            "allies_elo_sum": 0.0,
        }
        teams_state[pair_key] = rec
    else:
        # Atualiza nomes/países mais recentes
        by_pid = {int(p["profile_id"]): p for p in members}
        rec["players"] = [by_pid.get(int(p["profile_id"]), p) for p in rec["players"]]

    rec["total"] = int(rec["total"]) + 1
    if won:
        rec["wins"] = int(rec["wins"]) + 1
    else:
        rec["losses"] = int(rec["losses"]) + 1

    if completion_ts >= int(rec["last_match_date"]):
        rec["last_match_date"] = int(completion_ts)
        prev_streak = int(rec["streak"])
        if won:
            rec["streak"] = prev_streak + 1 if prev_streak > 0 else 1
        else:
            rec["streak"] = prev_streak - 1 if prev_streak < 0 else -1

    elo_val = avg_member_elo if avg_member_elo >= 500.0 else 0.0
    if elo_val > 0.0:
        if side == "axis":
            rec["axis_n"] = int(rec["axis_n"]) + 1
            rec["axis_elo_sum"] = round(float(rec["axis_elo_sum"]) + elo_val, 2)
        else:
            rec["allies_n"] = int(rec["allies_n"]) + 1
            rec["allies_elo_sum"] = round(float(rec["allies_elo_sum"]) + elo_val, 2)


def extract_daily_modes_from_matches(
    matches: list[dict[str, Any]],
    *,
    br_meta: dict[int, dict[str, Any]],
    smurf_pids: set[int],
    confirmed_foreign_pids: set[int],
    min_team_ts_3v3: int = 0,
    min_team_ts_4v4: int = 0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extrai em uma única passagem: `(team_events_3v3, team_events_4v4, race_matches_1v1)`."""
    events_3v3: list[dict[str, Any]] = []
    events_4v4: list[dict[str, Any]] = []
    race_1v1: list[dict[str, Any]] = []
    br_pid_set = set(br_meta.keys())

    for m in matches:
        if not isinstance(m, dict):
            continue
        mtype = int(m.get("matchtype_id") if m.get("matchtype_id") is not None else -1)
        if mtype not in AUTOMATCH_1V1_TYPES and mtype not in AUTOMATCH_3V3_TYPES and mtype not in AUTOMATCH_4V4_TYPES:
            continue
        platform = str(m.get("platform") or "").strip().lower()
        if platform and platform != "steam":
            continue
        match_id = int(m.get("id") or 0)
        if match_id <= 0:
            continue
        completion_ts = _normalize_unix_seconds(m.get("completiontime") or m.get("startgametime"))
        if completion_ts <= 0:
            continue
        reps = m.get("matchhistoryreportresults")
        if not isinstance(reps, list):
            continue

        # 1) Corrida BR 1v1 (Automatch BR x BR, sem smurfs e sem estrangeiros confirmados)
        if mtype in AUTOMATCH_1V1_TYPES and len(reps) == 2:
            r0, r1 = reps[0], reps[1]
            if not isinstance(r0, dict) or not isinstance(r1, dict):
                continue
            p0 = int(r0.get("profile_id") or 0)
            p1 = int(r1.get("profile_id") or 0)
            if p0 <= 0 or p1 <= 0 or p0 == p1:
                continue
            if p0 not in br_pid_set or p1 not in br_pid_set:
                continue
            if p0 in smurf_pids or p1 in smurf_pids:
                continue
            if p0 in confirmed_foreign_pids or p1 in confirmed_foreign_pids:
                continue
            w0 = int(r0.get("resulttype") or 0) == 1
            w1 = int(r1.get("resulttype") or 0) == 1
            if w0 == w1:
                continue
            win_pid, lose_pid = (p0, p1) if w0 else (p1, p0)
            race_1v1.append(
                {
                    "match_id": match_id,
                    "mode": "1v1",
                    "completed_at": completion_ts,
                    "map_name": strip_unsafe_chars(str(m.get("mapname") or ""))[:64],
                    "br_winners": [win_pid],
                    "br_losers": [lose_pid],
                    "winner_count": 1,
                    "loser_count": 1,
                    "matchtype_id": mtype,
                    "sources": ["coh3stats"],
                }
            )
            continue

        # 2) Times Arranjados 3v3 / 4v4
        if mtype in AUTOMATCH_3V3_TYPES:
            expected_size = 3
            min_ts = min_team_ts_3v3
            target_list = events_3v3
        elif mtype in AUTOMATCH_4V4_TYPES:
            expected_size = 4
            min_ts = min_team_ts_4v4
            target_list = events_4v4
        else:
            continue

        if completion_ts <= min_ts or len(reps) != expected_size * 2:
            continue

        top_mhm: dict[int, float] = {}
        for mem in m.get("matchhistorymember") or []:
            if isinstance(mem, dict):
                mpid = int(mem.get("profile_id") or 0)
                try:
                    or_val = float(mem.get("oldrating") or 0.0)
                except (TypeError, ValueError):
                    or_val = 0.0
                if mpid > 0 and or_val >= 500.0:
                    top_mhm[mpid] = or_val

        top_profs: dict[int, dict[str, Any]] = {}
        for pr in m.get("profiles") or []:
            if isinstance(pr, dict):
                ppid = int(pr.get("profile_id") or 0)
                if ppid > 0:
                    top_profs[ppid] = pr

        by_team: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for rep in reps:
            if not isinstance(rep, dict):
                continue
            tid = rep.get("teamid")
            if tid in (0, 1):
                by_team[int(tid)].append(rep)
        if len(by_team) != 2:
            continue

        for tid in (0, 1):
            t_reps = by_team[tid]
            if len(t_reps) != expected_size:
                continue
            sides = {_race_side(int(r.get("race_id") or 0)) for r in t_reps}
            if len(sides) != 1 or "" in sides:
                continue
            side = next(iter(sides))

            pids = [int(r.get("profile_id") or 0) for r in t_reps]
            if any(pid <= 0 or pid in smurf_pids for pid in pids) or len(set(pids)) != expected_size:
                continue
            br_count = sum(1 for pid in pids if pid in br_pid_set)
            foreign_count = expected_size - br_count
            if foreign_count > MAX_FOREIGN_PLAYERS:
                continue

            results = {1 if int(r.get("resulttype") or 0) == 1 else 0 for r in t_reps}
            if len(results) != 1:
                continue
            won = next(iter(results)) == 1

            elos: list[float] = []
            members: list[dict[str, Any]] = []
            for r in t_reps:
                pid = int(r.get("profile_id") or 0)
                nested_mhm = r.get("matchhistorymember")
                old_r = float(nested_mhm.get("oldrating") or 0.0) if isinstance(nested_mhm, dict) else 0.0
                if old_r < 500.0 and pid in top_mhm:
                    old_r = top_mhm[pid]
                if old_r >= 500.0:
                    elos.append(old_r)

                if pid in br_meta:
                    bm = br_meta[pid]
                    members.append(
                        {
                            "profile_id": pid,
                            "steam_id": bm["steam_id"],
                            "alias": bm["alias"],
                            "country": bm["country"],
                            "is_foreign": False,
                            "is_veterano": bool(bm["is_veterano"]),
                        }
                    )
                else:
                    pr = top_profs.get(pid) or {}
                    f_country = str(pr.get("country") or "xx").strip().lower()
                    if not re.fullmatch(r"[a-z]{2}", f_country):
                        f_country = "xx"
                    f_alias = strip_unsafe_chars(str(pr.get("alias") or "")) or f"Player {pid}"
                    f_sid = extract_steam_id(pr.get("name") or "") or ""
                    members.append(
                        {
                            "profile_id": pid,
                            "steam_id": f_sid,
                            "alias": f_alias,
                            "country": f_country,
                            "is_foreign": True,
                            "is_veterano": False,
                        }
                    )

            avg_elo = round(sum(elos) / len(elos), 1) if elos else 0.0
            pair_key = "_".join(str(p) for p in sorted(pids))
            target_list.append(
                {
                    "match_id": match_id,
                    "pair_key": pair_key,
                    "side": side,
                    "members": members,
                    "won": won,
                    "avg_member_elo": avg_elo,
                    "completion_ts": completion_ts,
                }
            )

    return events_3v3, events_4v4, race_1v1


def build_arranged_teams_export(
    teams_state: dict[str, dict[str, Any]],
    *,
    mode: str,
    br_meta: dict[int, dict[str, Any]],
    smurf_pids: set[int],
    confirmed_foreign_pids: set[int],
    now_ts: int,
) -> dict[str, Any]:
    expected_size = 3 if mode == "3v3" else 4
    cutoff_ts = int(now_ts) - INACTIVE_DAYS_CUTOFF * 86400
    out_teams: list[dict[str, Any]] = []

    for pair_key, rec in teams_state.items():
        players_raw = rec.get("players") or []
        if len(players_raw) != expected_size:
            continue
        if any(int(p.get("profile_id") or 0) in smurf_pids for p in players_raw):
            continue

        last_match_date = int(rec.get("last_match_date") or 0)
        if last_match_date < cutoff_ts:
            continue

        total = int(rec.get("total") or 0)
        wins = int(rec.get("wins") or 0)
        losses = int(rec.get("losses") or 0)

        norm_players: list[dict[str, Any]] = []
        foreign_count = 0
        vet_count = 0
        for p in players_raw:
            pid = int(p.get("profile_id") or 0)
            bm = br_meta.get(pid)
            is_foreign = (bm is None) or (pid in confirmed_foreign_pids and not (bm and bm.get("is_veterano")))
            if is_foreign:
                foreign_count += 1
                norm_players.append(
                    {
                        "profile_id": pid,
                        "steam_id": str(p.get("steam_id") or ""),
                        "alias": str(p.get("alias") or f"Player {pid}"),
                        "current_alias": str(p.get("alias") or f"Player {pid}"),
                        "country": str(p.get("country") or "xx").lower(),
                        "is_expat": False,
                        "is_foreign": True,
                        "is_veterano": False,
                        "smurf_of": "",
                        "is_smurf": False,
                    }
                )
            else:
                assert bm is not None
                is_vet = bool(bm.get("is_veterano"))
                if is_vet:
                    vet_count += 1
                c_code = str(bm.get("country") or "br").lower()
                norm_players.append(
                    {
                        "profile_id": pid,
                        "steam_id": bm["steam_id"] or str(p.get("steam_id") or ""),
                        "alias": bm["alias"],
                        "current_alias": bm["alias"],
                        "country": c_code,
                        "is_expat": c_code != "br",
                        "is_foreign": False,
                        "is_veterano": is_vet,
                        "smurf_of": "",
                        "is_smurf": False,
                    }
                )

        if foreign_count > MAX_FOREIGN_PLAYERS:
            continue
        req_games = MIN_TOTAL_GAMES_WITH_FOREIGN if foreign_count > 0 else MIN_TOTAL_GAMES_BR
        if total < req_games:
            continue

        axis_n = int(rec.get("axis_n") or 0)
        allies_n = int(rec.get("allies_n") or 0)
        axis_elo = int(round(float(rec["axis_elo_sum"]) / axis_n)) if axis_n >= MIN_GAMES_PER_SIDE and float(rec.get("axis_elo_sum") or 0) > 0 else None
        allies_elo = int(round(float(rec["allies_elo_sum"]) / allies_n)) if allies_n >= MIN_GAMES_PER_SIDE and float(rec.get("allies_elo_sum") or 0) > 0 else None
        sides: list[str] = []
        cal_elos: list[int] = []
        if axis_elo is not None:
            sides.append("axis")
            cal_elos.append(axis_elo)
        if allies_elo is not None:
            sides.append("allies")
            cal_elos.append(allies_elo)
        if not cal_elos:
            continue

        avg_elo = round(sum(cal_elos) / len(cal_elos), 1)
        ratio = round((wins * 100.0) / total, 1) if total > 0 else 0.0
        out_teams.append(
            {
                "pair_key": pair_key,
                "mode": mode,
                "team_ids": {},
                "players": norm_players,
                "sides": sides,
                "avg_elo": avg_elo,
                "axis_elo": axis_elo,
                "allies_elo": allies_elo,
                "wins": wins,
                "losses": losses,
                "total": total,
                "ratio": ratio,
                "streak": int(rec.get("streak") or 0),
                "last_match_date": last_match_date,
                "veteranos_count": vet_count,
                "has_veterano": vet_count > 0,
                "all_veteranos": foreign_count == 0 and vet_count == expected_size,
                "foreign_count": foreign_count,
                "has_foreign": foreign_count > 0,
                "has_smurf": False,
                "inactive_fallback": False,
                "coh3stats_url": f"https://coh3stats.com/players/{norm_players[0]['profile_id']}",
                "br_rank": 0,
            }
        )

    out_teams.sort(
        key=lambda t: (
            -float(t["avg_elo"]),
            -len(t["sides"]),
            -int(t["wins"]),
            -int(t["total"]),
            -int(t["last_match_date"]),
            str(t["pair_key"]),
        )
    )
    for idx, t in enumerate(out_teams, start=1):
        t["br_rank"] = idx

    return {
        "updated_at": int(now_ts),
        "source": "coh3stats_open_data_daily_incremental",
        "mode": mode,
        "methodology": "seed_full_history_plus_daily_open_data_br_or_minority_foreign_gt10_no_smurfs_active_30d",
        "inactive_days_cutoff": INACTIVE_DAYS_CUTOFF,
        "min_games_per_side": MIN_GAMES_PER_SIDE,
        "min_total_games": MIN_TOTAL_GAMES_BR,
        "min_total_games_with_foreign": MIN_TOTAL_GAMES_WITH_FOREIGN,
        "max_foreign_players": MAX_FOREIGN_PLAYERS,
        "top_n_limit": 0,
        "total_teams": len(out_teams),
        "active_teams": len(out_teams),
        "veteranos_teams_count": sum(1 for t in out_teams if t["has_veterano"]),
        "foreign_mixed_teams_count": sum(1 for t in out_teams if t["has_foreign"]),
        "teams": out_teams,
    }


def _build_corrida_export(
    existing_doc: dict[str, Any] | None,
    new_matches: list[dict[str, Any]],
    *,
    scanned_profiles: int,
    now_ts: int,
) -> dict[str, Any]:
    by_mid: dict[int, dict[str, Any]] = {}
    for m in (existing_doc or {}).get("matches") or []:
        if isinstance(m, dict) and m.get("match_id"):
            by_mid[int(m["match_id"])] = dict(m)
    added = 0
    for nm in new_matches:
        mid = int(nm["match_id"])
        if mid in by_mid:
            continue
        nm_copy = dict(nm)
        nm_copy["stored_at"] = int(now_ts)
        by_mid[mid] = nm_copy
        added += 1

    ordered = sorted(
        by_mid.values(),
        key=lambda x: (-int(x.get("completed_at") or 0), -int(x.get("match_id") or 0)),
    )
    by_source = {"coh3stats": 0, "relic": 0, "github": 0, "archive": 0}
    multi = 0
    for m in ordered:
        srcs = [str(s) for s in (m.get("sources") or []) if str(s) in by_source]
        if len(set(srcs)) >= 2:
            multi += 1
        for s in set(srcs):
            by_source[s] += 1

    logger.info("Corrida BR 1v1: +%d partida(s) nova(s) (total %d).", added, len(ordered))
    return {
        "season_year": int((existing_doc or {}).get("season_year") or 2027),
        "phase": str((existing_doc or {}).get("phase") or "preseason"),
        "source": "official_json",
        "updated_at": int(now_ts),
        "scanned_profiles": max(int(scanned_profiles), int((existing_doc or {}).get("scanned_profiles") or 0)),
        "total_matches": len(ordered),
        "cross_ref_stats": {
            "totalStored": len(ordered),
            "multiSourceVerified": multi,
            "bySource": by_source,
        },
        "matches": ordered,
    }


def sync_daily_modes(
    base_dir: Path,
    *,
    now_ts: int | None = None,
    max_scan_seconds: float = MAX_SCAN_SECONDS_DEFAULT,
) -> dict[str, Any]:
    ref_ts = int(now_ts if now_ts is not None else time.time())
    state_path = base_dir / STATE_FILENAME
    p3_path = base_dir / TEAMS_3V3_FILENAME
    p4_path = base_dir / TEAMS_4V4_FILENAME
    corr_path = base_dir / CORRIDA_FILENAME

    comm_doc = _fetch_remote_br_community()
    confirmed_foreign = _fetch_remote_suspected_foreign()
    br_meta, _, smurf_pids = _build_br_catalog(base_dir, comm_doc, confirmed_foreign)
    logger.info(
        "Catálogo BR para 3v3/4v4/Corrida: %d contas principais (%d smurfs, %d estrangeiros confirmados).",
        len(br_meta),
        len(smurf_pids),
        len(confirmed_foreign),
    )

    state = _load_json_safe(state_path)
    p3_doc = _load_json_safe(p3_path)
    p4_doc = _load_json_safe(p4_path)
    corr_doc = _load_json_safe(corr_path)

    if state is None:
        seed_3_ts, teams_3_state = _seed_team_state_from_doc(p3_doc)
        seed_4_ts, teams_4_state = _seed_team_state_from_doc(p4_doc)
        state = {
            "schema_version": 1,
            "seed_3v3_ts": seed_3_ts,
            "seed_4v4_ts": seed_4_ts,
            "processed_days": [],
            "applied_match_ids": [],
            "teams_3v3": teams_3_state,
            "teams_4v4": teams_4_state,
        }
    seed_3_ts = int(state.get("seed_3v3_ts") or 0)
    seed_4_ts = int(state.get("seed_4v4_ts") or 0)
    processed_days: set[int] = {int(d) for d in (state.get("processed_days") or [])}
    applied_mids: list[str] = [str(x) for x in (state.get("applied_match_ids") or [])]
    applied_set: set[str] = set(applied_mids)

    today_mid = _utc_midnight(ref_ts)
    start_floor = min(
        [ts for ts in (seed_3_ts, seed_4_ts) if ts > 0]
        or [today_mid - DEFAULT_BOOTSTRAP_LOOKBACK_DAYS * 86400]
    )
    earliest_day = max(
        _utc_midnight(start_floor) - 86400,
        today_mid - 45 * 86400,
    )
    pending_days: list[int] = []
    d = earliest_day
    while d < today_mid:
        if d not in processed_days:
            pending_days.append(d)
        d += 86400
    pending_days.sort()

    client = Coh3StatsOpenDataClient(timeout_sec=35.0)
    new_race_matches: list[dict[str, Any]] = []
    t0 = time.monotonic()
    synced_days = 0

    if pending_days:
        logger.info("Varrendo %d dia(s) pendente(s) no COH3 Stats Open Data (3v3/4v4/Corrida 1v1)...", len(pending_days))
    for day_ts in pending_days:
        if synced_days > 0 and (time.monotonic() - t0) >= max_scan_seconds:
            logger.info("Orçamento %.0fs atingido (%d/%d dias); continua no próximo ciclo.", max_scan_seconds, synced_days, len(pending_days))
            break
        try:
            matches = client.fetch_day_matches(day_ts, retries=2)
        except Exception as exc:
            logger.warning("Falha ao baixar dump dia %d: %s", day_ts, redact_secrets(exc))
            continue
        if matches is None:
            # Dia ainda não publicado se recente (<=2d); marca como verificado se antigo
            if (today_mid - day_ts) > 2 * 86400:
                processed_days.add(day_ts)
            continue

        ev3, ev4, r1 = extract_daily_modes_from_matches(
            matches,
            br_meta=br_meta,
            smurf_pids=smurf_pids,
            confirmed_foreign_pids=confirmed_foreign,
            min_team_ts_3v3=seed_3_ts,
            min_team_ts_4v4=seed_4_ts,
        )
        del matches

        for ev in ev3:
            key = f"3:{ev['match_id']}:{ev['pair_key']}"
            if key in applied_set:
                continue
            applied_set.add(key)
            applied_mids.append(key)
            _apply_team_match(
                state["teams_3v3"],
                pair_key=ev["pair_key"],
                side=ev["side"],
                members=ev["members"],
                won=ev["won"],
                avg_member_elo=ev["avg_member_elo"],
                completion_ts=ev["completion_ts"],
            )
        for ev in ev4:
            key = f"4:{ev['match_id']}:{ev['pair_key']}"
            if key in applied_set:
                continue
            applied_set.add(key)
            applied_mids.append(key)
            _apply_team_match(
                state["teams_4v4"],
                pair_key=ev["pair_key"],
                side=ev["side"],
                members=ev["members"],
                won=ev["won"],
                avg_member_elo=ev["avg_member_elo"],
                completion_ts=ev["completion_ts"],
            )
        new_race_matches.extend(r1)
        processed_days.add(day_ts)
        synced_days += 1
        logger.info("Dia %s processado: 3v3=%d, 4v4=%d, 1v1_BR=%d.", datetime.fromtimestamp(day_ts, tz=timezone.utc).strftime("%Y-%m-%d"), len(ev3), len(ev4), len(r1))

    # Mantém estado compacto
    state["updated_at"] = ref_ts
    state["processed_days"] = sorted(processed_days)[-120:]
    state["applied_match_ids"] = applied_mids[-MAX_APPLIED_MATCH_IDS:]

    out_3v3 = build_arranged_teams_export(
        state["teams_3v3"],
        mode="3v3",
        br_meta=br_meta,
        smurf_pids=smurf_pids,
        confirmed_foreign_pids=confirmed_foreign,
        now_ts=ref_ts,
    )
    out_4v4 = build_arranged_teams_export(
        state["teams_4v4"],
        mode="4v4",
        br_meta=br_meta,
        smurf_pids=smurf_pids,
        confirmed_foreign_pids=confirmed_foreign,
        now_ts=ref_ts,
    )
    out_corrida = _build_corrida_export(
        corr_doc,
        new_race_matches,
        scanned_profiles=len(br_meta),
        now_ts=ref_ts,
    )

    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, separators=(",", ":")) + "\n")
    atomic_write_text(p3_path, json.dumps(out_3v3, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(p4_path, json.dumps(out_4v4, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(corr_path, json.dumps(out_corrida, ensure_ascii=False, separators=(",", ":")) + "\n")

    logger.info(
        "Concluído: 3v3=%d times, 4v4=%d times, Corrida 1v1=%d confrontos (%d dia(s) varrido(s)).",
        out_3v3["total_teams"],
        out_4v4["total_teams"],
        out_corrida["total_matches"],
        synced_days,
    )
    return {"3v3": out_3v3, "4v4": out_4v4, "corrida": out_corrida, "synced_days": synced_days}


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    try:
        sync_daily_modes(base_dir)
    except Exception as exc:
        logger.error("Falha na sincronização diária de 3v3/4v4/Corrida BR: %s", redact_secrets(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
