#!/usr/bin/env python3
"""Rotina diária de Skill Points, Anti-Carry v4 e deltas (vs. dia BRT anterior) para toda a comunidade BR (ativos e inativos)."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import logging
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from anti_carry import (
    ANTI_CARRY_VERSION,
    KNOWN_SMURF_PIDS,
    MODE_ELO_OFFSET,
    build_peer_elo_hints_from_combat_rows,
    build_shared_anti_carry_context,
    build_smurf_owner_maps,
    resolve_smurf_owner_name,
)
from arranged_teams import AUTOMATCH_2V2_TYPES, _normalize_unix_seconds
from battlegroup_champions import extract_automatch_combat_rows
from comebacks import _fetch_remote_br_community
from relic_ranking import (
    ALLOWED_RELIC_HOSTS,
    BASE_URL as RELIC_BASE_URL,
    TITLE_STEAM,
    UNIFIED_BASE_ELO,
    UNIFIED_MIN_GAMES_PER_QUEUE,
    UNIFIED_MODES_ORDER,
    UNIFIED_MODE_WEIGHTS,
    UNIFIED_SECONDARY_BONUS_RATE,
    RelicRankingClient,
    compute_unified_skill_ranking,
    fetch_custom_players_stats,
)
from roster import extract_steam_id, is_excluded_suspected_foreign_pid
from security import (
    RateLimiter,
    atomic_write_text,
    configure_secure_logging,
    get_thread_no_redirect_https_opener,
    read_bounded_http_body,
    redact_secrets,
    validate_https_endpoint,
)

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.community_deltas")

_BRT_TZ = timezone(timedelta(hours=-3))
ACTIVE_LOOKBACK_DAYS = 45
OUTPUT_FILENAME = "community_sp_deltas_br.json"
RELIC_STATS_FILENAME = "radar_relic_stats.json"
CACHE_FILENAME = "community_anticarry_cache.json"
CACHE_SCHEMA_VERSION = 1
MAX_SP_VALUE = 6000
MAX_ELO_VALUE = 3500
MAX_TEAM_ROWS_PER_PLAYER = 40
MAX_2V2_PAIRS_PER_PLAYER = 50
ACTIVE_CACHE_REFRESH_SEC = 7 * 86400
MAX_HISTORY_FETCHES_PER_RUN = 1200
MAX_RELIC_RECENT_BYTES = 2 * 1024 * 1024
COVERAGE_TAG = "all_br_active_and_dormant_live_relic"

_RELIC_HISTORY_LIMITER = RateLimiter(min_interval_sec=0.12)


def _brt_date_str(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(int(ts), tz=_BRT_TZ).strftime("%Y-%m-%d")


def _compact_num(val: float, decimals: int = 1) -> int | float:
    rounded = round(float(val), decimals)
    if rounded == 0.0:
        return 0
    return int(rounded) if rounded.is_integer() else rounded


def compute_player_mode_elos_and_sp(
    player_stat: dict[str, Any],
    *,
    min_games: int = UNIFIED_MIN_GAMES_PER_QUEUE,
) -> tuple[int, dict[str, int]]:
    """Calcula Skill Points bruto (sem Anti-Carry) e melhor ELO calibrado por modo."""
    mode_max_elos: dict[str, int] = {}
    modes = player_stat.get("modes") or {}
    inactive_modes = player_stat.get("inactive_modes") or {}

    for mode in UNIFIED_MODES_ORDER:
        best: tuple[int, int, int] | None = None  # (elo, games, is_active)
        for is_active, bucket in ((1, modes), (0, inactive_modes)):
            if not isinstance(bucket, dict):
                continue
            for st in bucket.values():
                if not isinstance(st, dict) or st.get("mode") != mode:
                    continue
                elo = int(round(float(st.get("elo") or 0)))
                games = int(st.get("wins") or 0) + int(st.get("losses") or 0)
                if elo <= 0 or elo > MAX_ELO_VALUE or games < min_games:
                    continue
                cand = (elo, games, is_active)
                if best is None or cand > best:
                    best = cand
        if best is not None:
            mode_max_elos[mode] = best[0]

    if not mode_max_elos:
        return 0, {}

    valid: list[tuple[float, float, int]] = []
    for mode, elo in mode_max_elos.items():
        w = UNIFIED_MODE_WEIGHTS[mode]
        ws = UNIFIED_BASE_ELO + (float(elo) - UNIFIED_BASE_ELO) * w
        valid.append((ws, w, elo))

    valid.sort(reverse=True)
    anchor_ws = valid[0][0]
    bonus = sum(
        UNIFIED_SECONDARY_BONUS_RATE * max(0.0, ws - UNIFIED_BASE_ELO)
        for ws, _, _ in valid[1:]
    )
    sp = int(round(anchor_ws + bonus))
    if sp <= 0 or sp > MAX_SP_VALUE:
        return 0, {}
    return sp, mode_max_elos


def has_calibrated_queue(
    player_stat: dict[str, Any],
    *,
    min_games: int = UNIFIED_MIN_GAMES_PER_QUEUE,
) -> bool:
    for bucket_name in ("modes", "inactive_modes"):
        bucket = player_stat.get(bucket_name)
        if not isinstance(bucket, dict):
            continue
        for st in bucket.values():
            if not isinstance(st, dict):
                continue
            elo = float(st.get("elo") or 0)
            games = int(st.get("wins") or 0) + int(st.get("losses") or 0)
            if 0 < elo <= MAX_ELO_VALUE and games >= min_games:
                return True
    return False


def _is_smurf_record(pid: int, row: dict[str, Any] | None) -> bool:
    if pid in KNOWN_SMURF_PIDS:
        return True
    if not isinstance(row, dict):
        return False
    if row.get("is_smurf") is True:
        return True
    return bool(resolve_smurf_owner_name(pid, row))


def select_target_community_players(
    comm_doc: dict[str, Any],
    *,
    now_ts: int,
    lookback_days: int = ACTIVE_LOOKBACK_DAYS,
    exclude_pids: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Seleciona todos os jogadores BR com partida nos últimos `lookback_days` dias."""
    cutoff_ts = now_ts - lookback_days * 86400
    excluded = exclude_pids or set()
    seen: set[int] = set()
    targets: list[dict[str, Any]] = []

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
            if pid <= 0 or pid in excluded or pid in seen:
                continue
            if _is_smurf_record(pid, row):
                continue
            lmd = int(row.get("last_match_date") or 0)
            if lmd < cutoff_ts:
                continue
            sid = extract_steam_id(row.get("steam_id"))
            seen.add(pid)
            target: dict[str, Any] = {"profile_id": pid}
            if sid:
                target["steam_id"] = sid
            targets.append(target)

    targets.sort(key=lambda x: int(x["profile_id"]))
    return targets


def select_dormant_candidate_players(
    comm_doc: dict[str, Any],
    *,
    exclude_pids: set[int] | None = None,
    existing_pids: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Seleciona todos os jogadores BR inativos/dormentes com potencial de fila calibrada (>=10 jogos ou ELO>0)."""
    excluded = exclude_pids or set()
    known = existing_pids or set()
    seen: set[int] = set()
    targets: list[dict[str, Any]] = []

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
            if pid <= 0 or pid in excluded or pid in seen:
                continue
            if _is_smurf_record(pid, row) or is_excluded_suspected_foreign_pid(pid):
                continue
            max_elo = int(row.get("max_elo") or 0)
            total_matches = int(row.get("total_matches") or 0)
            if bucket_name != "players" and max_elo <= 0 and total_matches < UNIFIED_MIN_GAMES_PER_QUEUE and pid not in known:
                continue
            sid = extract_steam_id(row.get("steam_id"))
            seen.add(pid)
            target: dict[str, Any] = {"profile_id": pid}
            if sid:
                target["steam_id"] = sid
            targets.append(target)

    targets.sort(key=lambda x: int(x["profile_id"]))
    return targets


def _normalize_relic_player(pid: int, raw: dict[str, Any]) -> dict[str, Any]:
    alias = str(raw.get("alias") or raw.get("current_alias") or raw.get("original_alias") or f"Player {pid}")
    modes = raw.get("modes") if isinstance(raw.get("modes"), dict) else {}
    inactive_modes = raw.get("inactive_modes") if isinstance(raw.get("inactive_modes"), dict) else {}
    total_wins = int(raw.get("total_wins") or 0)
    total_losses = int(raw.get("total_losses") or 0)
    max_elo = int(raw.get("max_elo") or 0)
    if total_wins == 0 and total_losses == 0:
        for bucket in (modes, inactive_modes):
            for st in bucket.values():
                if isinstance(st, dict):
                    total_wins += int(st.get("wins") or 0)
                    total_losses += int(st.get("losses") or 0)
                    elo_v = int(round(float(st.get("elo") or 0)))
                    if elo_v > max_elo:
                        max_elo = elo_v
    return {
        "profile_id": int(pid),
        "alias": alias,
        "current_alias": str(raw.get("current_alias") or alias),
        "original_alias": str(raw.get("original_alias") or alias),
        "steam_id": extract_steam_id(raw.get("steam_id")) or "",
        "country": str(raw.get("country") or "br").lower(),
        "level": int(raw.get("level") or 0),
        "max_elo": max_elo,
        "total_wins": total_wins,
        "total_losses": total_losses,
        "smurf_of": str(raw.get("smurf_of") or ""),
        "is_smurf": bool(raw.get("is_smurf") or pid in KNOWN_SMURF_PIDS or raw.get("smurf_of")),
        "modes": modes,
        "inactive_modes": inactive_modes,
        "last_match_date": int(raw.get("last_match_date") or 0),
        "is_custom": bool(raw.get("is_custom")),
    }


def _compact_queue_map(raw_modes: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_modes, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, st in raw_modes.items():
        if not isinstance(st, dict):
            continue
        slim: dict[str, Any] = {
            "mode": str(st.get("mode") or ""),
            "faction": str(st.get("faction") or ""),
            "elo": int(round(float(st.get("elo") or 0))),
            "wins": int(st.get("wins") or 0),
            "losses": int(st.get("losses") or 0),
            "lastmatchdate": int(st.get("lastmatchdate") or 0),
        }
        rank_val = int(st.get("rank") or 0)
        if rank_val > 0:
            slim["rank"] = rank_val
        out[str(key)] = slim
    return out


def build_radar_relic_stats_export(
    players_by_pid: dict[int, dict[str, Any]],
    calibrated_pids: list[int],
    *,
    now_ts: int,
) -> dict[str, Any]:
    """Exporta snapshot diário enxuto compatível com `radar_relic_stats.json` (sem regionrank/streak/rank<=0)."""
    out_players: dict[str, dict[str, Any]] = {}
    for pid in sorted(calibrated_pids):
        rec = players_by_pid.get(int(pid))
        if not isinstance(rec, dict):
            continue
        out_players[str(pid)] = {
            "profile_id": int(pid),
            "alias": str(rec.get("current_alias") or rec.get("alias") or f"Player {pid}"),
            "steam_id": str(rec.get("steam_id") or ""),
            "country": str(rec.get("country") or "br").lower(),
            "level": int(rec.get("level") or 0),
            "max_elo": int(rec.get("max_elo") or 0),
            "total_wins": int(rec.get("total_wins") or 0),
            "total_losses": int(rec.get("total_losses") or 0),
            "last_match_date": int(rec.get("last_match_date") or 0),
            "modes": _compact_queue_map(rec.get("modes")),
            "inactive_modes": _compact_queue_map(rec.get("inactive_modes")),
        }
    return {
        "updated_at": int(now_ts),
        "source": "relic_api_live_community_deltas_slim",
        "count": len(out_players),
        "players": out_players,
    }


def _load_veterano_pids_and_records(base_dir: Path) -> tuple[set[int], dict[int, dict[str, Any]]]:
    vet_pids: set[int] = set()
    records: dict[int, dict[str, Any]] = {}

    steam_path = base_dir / "jogadores_br_steam.json"
    if steam_path.is_file():
        try:
            sdoc = json.loads(steam_path.read_text(encoding="utf-8-sig"))
            for row in sdoc.get("players") or []:
                if not isinstance(row, dict):
                    continue
                pid = int(row.get("profile_id") or 0)
                if pid <= 0:
                    continue
                rec = _normalize_relic_player(pid, row)
                records[pid] = rec
                if rec.get("is_custom"):
                    vet_pids.add(pid)
        except Exception as exc:
            logger.warning("Falha ao ler jogadores_br_steam.json: %s", redact_secrets(exc))

    unified_path = base_dir / "ranking_unificado_br.json"
    if unified_path.is_file():
        try:
            doc = json.loads(unified_path.read_text(encoding="utf-8-sig"))
            for row in doc.get("rankings") or []:
                if not isinstance(row, dict) or not row.get("profile_id"):
                    continue
                pid = int(row["profile_id"])
                vet_pids.add(pid)
                existing = records.get(pid)
                if existing is not None:
                    existing["mode_max_elos"] = row.get("mode_max_elos") or {}
                    existing["skill_points"] = float(row.get("skill_points") or 0.0)
                    existing["max_elo"] = max(
                        int(existing.get("max_elo") or 0),
                        int(row.get("max_elo") or 0),
                    )
                    existing["total_matches"] = max(
                        int(existing.get("total_wins") or 0) + int(existing.get("total_losses") or 0),
                        int(row.get("total") or 0),
                    )
                    existing["inactive_fallback"] = bool(row.get("inactive_fallback"))
                    existing["smurf_of"] = str(row.get("smurf_of") or existing.get("smurf_of") or "")
                    existing["is_smurf"] = bool(row.get("is_smurf") or existing.get("is_smurf"))
                    existing["last_match_date"] = max(
                        int(existing.get("last_match_date") or 0),
                        int(row.get("last_match_date") or 0),
                    )
                    existing["is_custom"] = True
                else:
                    rec = _normalize_relic_player(pid, row)
                    rec["mode_max_elos"] = row.get("mode_max_elos") or {}
                    rec["skill_points"] = float(row.get("skill_points") or 0.0)
                    rec["total_matches"] = int(row.get("total") or 0)
                    rec["inactive_fallback"] = bool(row.get("inactive_fallback"))
                    rec["is_custom"] = True
                    records[pid] = rec
        except Exception as exc:
            logger.warning("Falha ao ler ranking_unificado_br.json: %s", redact_secrets(exc))

    return vet_pids, records


def _load_db_anticarry_seed(db_path: Path) -> tuple[list[dict[str, Any]], list[tuple[int, int, int, int]]]:
    """Lê (read-only) `bg_combat_matches` e `arranged_2v2_matches` de `ranking_cache.db` sem mutar o banco."""
    if not db_path.is_file() or db_path.is_symlink():
        return [], []
    combat_rows: list[dict[str, Any]] = []
    pairs_2v2: list[tuple[int, int, int, int]] = []
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as conn:
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    """
                    SELECT match_id, profile_id, mode, my_elo, ally_elo_gap,
                           dmg_vs_ally, kills_vs_ally, carried_match, completion_ts
                    FROM bg_combat_matches
                    WHERE mode != '1v1'
                    """
                ).fetchall()
                combat_rows = [dict(r) for r in rows]
            except sqlite3.OperationalError:
                pass
            try:
                prows = conn.execute(
                    "SELECT match_id, p1_id, p2_id, won FROM arranged_2v2_matches"
                ).fetchall()
                pairs_2v2 = [
                    (int(r["match_id"]), int(r["p1_id"]), int(r["p2_id"]), int(r["won"]))
                    for r in prows
                ]
            except sqlite3.OperationalError:
                pass
    except Exception as exc:
        logger.warning("Falha ao ler ranking_cache.db em modo somente leitura: %s", redact_secrets(exc))
    return combat_rows, pairs_2v2


def extract_history_anticarry_bundle(
    match_history: list[dict[str, Any]],
    target_pid: int,
    *,
    smurf_elo_map: dict[int, float] | None = None,
) -> tuple[list[list[Any]], list[list[int]], dict[str, float], dict[str, int]]:
    """Extrai linhas de equipe, pares 2v2 e hints de ELO dos aliados de `getRecentMatchHistoryByProfileId`."""
    team_rows: list[list[Any]] = []
    pairs_2v2: list[list[int]] = []
    peer_adj: dict[str, float] = {}
    peer_1v1: dict[str, int] = {}
    seen_team_mids: set[int] = set()
    seen_pair_mids: set[int] = set()
    target_set = {int(target_pid)}
    smurf_elos = smurf_elo_map or {}

    for m in match_history:
        if not isinstance(m, dict):
            continue
        match_id = int(m.get("id") or 0)
        if match_id <= 0:
            continue

        # 1) Hints de ELO de parceiros e 1v1 (inclusive parceiros estrangeiros / fora da lista BR)
        mtype = int(m.get("matchtype_id") if m.get("matchtype_id") is not None else -1)
        top_elo: dict[int, float] = {}
        for mem in m.get("matchhistorymember") or []:
            if isinstance(mem, dict):
                mpid = int(mem.get("profile_id") or 0)
                try:
                    old_r = float(mem.get("oldrating") or 0.0)
                except (TypeError, ValueError):
                    old_r = 0.0
                if mpid > 0 and old_r >= 500.0:
                    top_elo[mpid] = old_r

        reps = m.get("matchhistoryreportresults") or []
        my_tid: int | None = None
        parsed_team_members: list[tuple[int, int, int, float]] = []  # (pid, tid, won, old_elo)
        for rep in reps:
            if not isinstance(rep, dict):
                continue
            rpid = int(rep.get("profile_id") or 0)
            rtid = rep.get("teamid")
            if rpid <= 0 or rtid is None:
                continue
            itid = int(rtid)
            if rpid == int(target_pid):
                my_tid = itid
            nested = rep.get("matchhistorymember")
            old_r = float(nested.get("oldrating") or 0.0) if isinstance(nested, dict) else 0.0
            if old_r < 500.0 and rpid in top_elo:
                old_r = top_elo[rpid]
            won = 1 if int(rep.get("resulttype") or 0) == 1 else 0
            parsed_team_members.append((rpid, itid, won, old_r if old_r >= 500.0 else 0.0))

        # 2) Extração de pares 2v2 (matchtype 2 = 2v2 Ranked, 21 = 2v2 Unranked)
        if mtype in AUTOMATCH_2V2_TYPES and my_tid is not None and match_id not in seen_pair_mids:
            my_team = [x for x in parsed_team_members if x[1] == my_tid]
            if len(my_team) == 2 and len(parsed_team_members) == 4:
                mates = [x for x in my_team if x[0] != int(target_pid)]
                me_info = [x for x in my_team if x[0] == int(target_pid)]
                if len(mates) == 1 and len(me_info) == 1:
                    mate_pid, _, _, mate_elo = mates[0]
                    my_won = me_info[0][2]
                    seen_pair_mids.add(match_id)
                    p1, p2 = sorted((int(target_pid), int(mate_pid)))
                    pairs_2v2.append([match_id, p1, p2, my_won])
                    if mate_elo >= 500.0:
                        mk = str(mate_pid)
                        adj = round(mate_elo + MODE_ELO_OFFSET["2v2"], 1)
                        if adj > peer_adj.get(mk, 0.0):
                            peer_adj[mk] = adj
        elif mtype in (1, 20) and len(parsed_team_members) == 2:
            for rpid, _, _, old_r in parsed_team_members:
                if rpid == int(target_pid) and old_r >= 500.0:
                    rk = str(rpid)
                    val_1v1 = int(round(old_r))
                    if val_1v1 > peer_1v1.get(rk, 0):
                        peer_1v1[rk] = val_1v1

        # 3) Linhas de combate Automatch em equipe (mesmo extrator oficial de Battlegroups/Veteranos)
        if match_id in seen_team_mids:
            continue
        rows = extract_automatch_combat_rows(m, target_set, smurf_elo_map=smurf_elos)
        for row in rows:
            mode = str(row.get("mode") or "")
            if mode == "1v1":
                continue
            seen_team_mids.add(match_id)
            completion_ts = int(row.get("completion_ts") or _normalize_unix_seconds(m.get("completiontime") or m.get("startgametime")))
            team_rows.append(
                [
                    match_id,
                    mode,
                    round(float(row.get("ally_elo_gap") or 0.0), 1),
                    round(float(row.get("dmg_vs_ally") or 1.0), 3),
                    round(float(row.get("kills_vs_ally") or 1.0), 3),
                    int(row.get("carried_match") or 0),
                    round(float(row.get("my_elo") or 0.0), 1),
                    completion_ts,
                ]
            )

    team_rows.sort(key=lambda r: (int(r[7]), int(r[0])), reverse=True)
    pairs_2v2.sort(key=lambda r: int(r[0]), reverse=True)
    return (
        team_rows[:MAX_TEAM_ROWS_PER_PLAYER],
        pairs_2v2[:MAX_2V2_PAIRS_PER_PLAYER],
        peer_adj,
        peer_1v1,
    )


def _fetch_player_recent_history(profile_id: int) -> list[dict[str, Any]] | None:
    base = RELIC_BASE_URL.rstrip("/")
    if not base.endswith("/community/leaderboard"):
        base += "/community/leaderboard"
    url = f"{base}/getRecentMatchHistoryByProfileId?title={TITLE_STEAM}&profile_id={int(profile_id)}"
    validate_https_endpoint(url, ALLOWED_RELIC_HOSTS, path_prefix="/community/leaderboard/")
    opener = get_thread_no_redirect_https_opener()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "CoH3-BR-Ranking-Unificado/1.0",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        _RELIC_HISTORY_LIMITER.wait()
        with opener.open(req, timeout=18.0) as resp:
            raw = read_bounded_http_body(resp, MAX_RELIC_RECENT_BYTES).decode("utf-8")
        data = json.loads(raw)
        stats = data.get("matchHistoryStats")
        return stats if isinstance(stats, list) else []
    except Exception:
        return None


def _load_telemetry_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file() or cache_path.is_symlink():
        return {"schema_version": CACHE_SCHEMA_VERSION, "by_pid": {}}
    try:
        loaded = json.loads(cache_path.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, dict) and isinstance(loaded.get("by_pid"), dict):
            return loaded
    except Exception as exc:
        logger.warning("Falha ao ler %s: %s", cache_path.name, redact_secrets(exc))
    return {"schema_version": CACHE_SCHEMA_VERSION, "by_pid": {}}


def _select_pids_needing_history_fetch(
    calibrated_pids: list[int],
    players_by_pid: dict[int, dict[str, Any]],
    cache_by_pid: dict[str, Any],
    *,
    now_ts: int,
    active_cutoff_ts: int,
    max_fetches: int = MAX_HISTORY_FETCHES_PER_RUN,
) -> list[int]:
    missing: list[tuple[int, int]] = []
    stale_active: list[tuple[int, int]] = []
    for pid in calibrated_pids:
        p = players_by_pid.get(pid) or {}
        lmd = int(p.get("last_match_date") or 0)
        entry = cache_by_pid.get(str(pid))
        if not isinstance(entry, dict) or not isinstance(entry.get("team_rows"), list):
            missing.append((-lmd, pid))
            continue
        cached_lmd = int(entry.get("lmd") or 0)
        fetched_at = int(entry.get("fetched_at") or 0)
        if lmd > cached_lmd:
            stale_active.append((-lmd, pid))
        elif lmd >= active_cutoff_ts and (now_ts - fetched_at) > ACTIVE_CACHE_REFRESH_SEC:
            stale_active.append((-lmd, pid))

    missing.sort()
    stale_active.sort()
    ordered = [pid for _, pid in missing] + [pid for _, pid in stale_active]
    return ordered[:max_fetches]


def _serialize_ranking_entry(
    entry: dict[str, Any],
    *,
    prev_entry: list[Any] | None,
    is_new_day: bool,
    is_migration: bool,
    team_n: int,
) -> list[Any]:
    curr_sp = round(float(entry.get("skill_points") or 0.0), 1)
    if prev_entry is not None and not is_migration and len(prev_entry) >= 3:
        prev_sp = float(prev_entry[0]) if is_new_day else float(prev_entry[1])
    else:
        prev_sp = curr_sp
    delta_sp = round(curr_sp - prev_sp, 1)

    m_raw = entry.get("mode_max_elos") or {}
    m_eff = entry.get("mode_effective_elos") or {}
    raw_sp = round(float(entry.get("raw_skill_points") or curr_sp), 1)
    carry_mult = round(float(entry.get("carry_mult") or 1.0), 4)
    carry_risk = round(float(entry.get("carry_risk") or 0.0), 3)
    carry_sp_delta = round(float(entry.get("carry_sp_delta") or 0.0), 1)
    carry_2v2_share = round(float(entry.get("carry_2v2_share") or 0.0), 1)
    avg_gap: int | float | None = (
        _compact_num(float(entry.get("avg_ally_elo_gap") or 0.0), 1)
        if team_n > 0
        else None
    )

    return [
        _compact_num(curr_sp, 1),
        _compact_num(prev_sp, 1),
        _compact_num(delta_sp, 1),
        int(round(float(m_raw.get("1v1") or 0))),
        int(round(float(m_raw.get("2v2") or 0))),
        int(round(float(m_raw.get("3v3") or 0))),
        int(round(float(m_raw.get("4v4") or 0))),
        _compact_num(raw_sp, 1),
        carry_mult,
        carry_risk,
        _compact_num(carry_sp_delta, 1),
        _compact_num(float(m_eff.get("2v2") or 0.0), 1),
        _compact_num(float(m_eff.get("3v3") or 0.0), 1),
        _compact_num(float(m_eff.get("4v4") or 0.0), 1),
        _compact_num(carry_2v2_share, 1),
        avg_gap,
        int(team_n),
    ]


def build_community_deltas_payload(
    *,
    existing_doc: dict[str, Any] | None,
    fresh_stats: dict[int, Any],
    now_ts: int,
    team_n_by_pid: dict[int, int] | None = None,
    inactive_pids: set[int] | None = None,
    exclude_pids: set[int] | None = None,
    all_br_active_ranks: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Combina o snapshot anterior com o cálculo atual (com Anti-Carry v4) preservando a base BRT.

    Formato compacto de cada entrada (17 campos) em `by_profile_id`:
      [0]  curr_sp          (SP final pós Anti-Carry v4)
      [1]  prev_sp          (SP base do dia BRT anterior)
      [2]  delta_sp         (variação diária curr_sp - prev_sp)
      [3]  elo_1v1
      [4]  elo_2v2
      [5]  elo_3v3
      [6]  elo_4v4
      [7]  raw_sp           (SP bruto sem Anti-Carry)
      [8]  carry_mult       (0.76..1.0)
      [9]  carry_risk       (0.0..1.0)
      [10] carry_sp_delta   (<= 0.0)
      [11] eff_elo_2v2
      [12] eff_elo_3v3
      [13] eff_elo_4v4
      [14] carry_2v2_share  (0.0..100.0 %)
      [15] avg_ally_elo_gap (float | null quando team_n == 0)
      [16] team_n           (qtd. de jogos de equipe avaliados)
    """
    today_brt = _brt_date_str(now_ts)
    prev_by_pid: dict[str, list[Any]] = {}
    prev_date_brt = ""
    prev_updated_at = 0
    saved_baseline_ts = 0
    saved_baseline_date = ""
    prev_ac_version = ""
    prev_rank_baseline_date = ""
    prev_all_br_ranks: dict[str, int] = {}
    prev_all_br_ranks_baseline: dict[str, int] = {}

    if isinstance(existing_doc, dict):
        prev_date_brt = str(existing_doc.get("date_brt") or "")
        prev_updated_at = int(existing_doc.get("updated_at") or 0)
        saved_baseline_ts = int(existing_doc.get("baseline_updated_at") or 0)
        saved_baseline_date = str(existing_doc.get("baseline_date_brt") or "")
        prev_ac_version = str(existing_doc.get("anti_carry_version") or "")
        prev_rank_baseline_date = str(existing_doc.get("rank_baseline_date_brt") or "")
        raw_ranks = existing_doc.get("all_br_rank_by_pid")
        if isinstance(raw_ranks, dict):
            for k, val in raw_ranks.items():
                if str(k).isdigit() and isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    prev_all_br_ranks[str(k)] = int(val)
        raw_ranks_base = existing_doc.get("all_br_rank_baseline_by_pid")
        if isinstance(raw_ranks_base, dict):
            for k, val in raw_ranks_base.items():
                if str(k).isdigit() and isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    prev_all_br_ranks_baseline[str(k)] = int(val)
        raw_map = existing_doc.get("by_profile_id")
        if isinstance(raw_map, dict):
            for k, val in raw_map.items():
                if not str(k).isdigit() or not isinstance(val, list) or len(val) < 3:
                    continue
                prev_by_pid[str(k)] = list(val[:17])

    is_migration = bool(prev_by_pid) and prev_ac_version != ANTI_CARRY_VERSION

    if is_migration:
        # Evita setas vermelhas artificiais no dia de ativação do Anti-Carry v4 para a comunidade
        baseline_updated_at = now_ts
        baseline_date_brt = today_brt
        is_new_day = False
    elif prev_by_pid and prev_date_brt and prev_date_brt != today_brt:
        baseline_updated_at = prev_updated_at
        baseline_date_brt = prev_date_brt
        is_new_day = True
    elif prev_by_pid and prev_date_brt == today_brt:
        baseline_updated_at = saved_baseline_ts or now_ts
        baseline_date_brt = saved_baseline_date or today_brt
        is_new_day = False
    else:
        baseline_updated_at = now_ts
        baseline_date_brt = today_brt
        is_new_day = False

    tn_map = team_n_by_pid or {}
    inact_set = inactive_pids or set()
    excl_set = exclude_pids or set()
    out_map: dict[str, list[Any]] = {}

    for pid, val in sorted(fresh_stats.items()):
        if pid in excl_set:
            continue
        pid_key = str(pid)
        prev_entry = prev_by_pid.get(pid_key)
        if isinstance(val, dict):
            out_map[pid_key] = _serialize_ranking_entry(
                val,
                prev_entry=prev_entry,
                is_new_day=is_new_day,
                is_migration=is_migration,
                team_n=int(tn_map.get(pid, 0)),
            )
        else:
            # Compatibilidade para testes/chamadores simples: (curr_sp, mode_elos)
            curr_sp, mode_elos = val
            synthetic = {
                "skill_points": float(curr_sp),
                "raw_skill_points": float(curr_sp),
                "carry_mult": 1.0,
                "carry_risk": 0.0,
                "carry_sp_delta": 0.0,
                "carry_2v2_share": 0.0,
                "avg_ally_elo_gap": 0.0,
                "mode_max_elos": mode_elos,
                "mode_effective_elos": mode_elos,
            }
            out_map[pid_key] = _serialize_ranking_entry(
                synthetic,
                prev_entry=prev_entry,
                is_new_day=is_new_day,
                is_migration=is_migration,
                team_n=int(tn_map.get(pid, 0)),
            )

    # Preserva apenas entradas v4 válidas ausentes por falha pontual (descarta legado de 7 campos ou excluídos)
    for pid_key, prev_entry in prev_by_pid.items():
        pid_int = int(pid_key)
        if pid_key in out_map or pid_int in excl_set or pid_int in KNOWN_SMURF_PIDS:
            continue
        if not is_migration and len(prev_entry) >= 17:
            out_map[pid_key] = list(prev_entry)

    ac_adjusted_cnt = sum(
        1 for v in out_map.values() if len(v) >= 11 and isinstance(v[10], (int, float)) and v[10] < 0
    )
    telemetry_cnt = sum(
        1 for v in out_map.values() if (len(v) >= 17 and int(v[16] or 0) > 0) or (len(v) >= 15 and float(v[14] or 0) > 0)
    )
    inactive_tracked = sum(1 for k in out_map if int(k) in inact_set)
    active_tracked = len(out_map) - inactive_tracked

    curr_all_br_ranks: dict[str, int] = {}
    if all_br_active_ranks:
        for pid, rk in sorted(all_br_active_ranks.items()):
            if pid > 0 and pid not in KNOWN_SMURF_PIDS and int(rk) > 0:
                curr_all_br_ranks[str(pid)] = int(rk)

    if not curr_all_br_ranks:
        rank_baseline_date_brt = prev_rank_baseline_date or today_brt
        all_br_ranks_out = dict(prev_all_br_ranks)
        all_br_ranks_baseline_out = dict(prev_all_br_ranks_baseline)
    elif is_migration or not prev_all_br_ranks:
        rank_baseline_date_brt = today_brt
        all_br_ranks_out = dict(curr_all_br_ranks)
        all_br_ranks_baseline_out = dict(curr_all_br_ranks)
    elif prev_date_brt and prev_date_brt != today_brt:
        rank_baseline_date_brt = prev_date_brt
        all_br_ranks_out = dict(curr_all_br_ranks)
        all_br_ranks_baseline_out = dict(prev_all_br_ranks)
    else:
        rank_baseline_date_brt = prev_rank_baseline_date or baseline_date_brt or today_brt
        all_br_ranks_out = dict(curr_all_br_ranks)
        all_br_ranks_baseline_out = (
            dict(prev_all_br_ranks_baseline) if prev_all_br_ranks_baseline else dict(curr_all_br_ranks)
        )

    return {
        "updated_at": int(now_ts),
        "date_brt": today_brt,
        "baseline_updated_at": int(baseline_updated_at),
        "baseline_date_brt": baseline_date_brt,
        "rank_baseline_date_brt": rank_baseline_date_brt,
        "anti_carry_version": ANTI_CARRY_VERSION,
        "coverage": COVERAGE_TAG,
        "anti_carry_adjusted_count": ac_adjusted_cnt,
        "telemetry_covered_count": telemetry_cnt,
        "active_tracked": active_tracked,
        "inactive_tracked": inactive_tracked,
        "lookback_days": ACTIVE_LOOKBACK_DAYS,
        "total_tracked": len(out_map),
        "all_br_rank_by_pid": dict(sorted(all_br_ranks_out.items(), key=lambda kv: int(kv[0]))),
        "all_br_rank_baseline_by_pid": dict(sorted(all_br_ranks_baseline_out.items(), key=lambda kv: int(kv[0]))),
        "by_profile_id": dict(sorted(out_map.items(), key=lambda kv: int(kv[0]))),
    }


def _collect_combined_anticarry_inputs(
    *,
    db_combat_rows: list[dict[str, Any]],
    db_pairs_2v2: list[tuple[int, int, int, int]],
    cache_by_pid: dict[str, Any],
    all_target_pids: set[int],
) -> tuple[list[dict[str, Any]], list[tuple[int, int, int]], dict[int, float], dict[int, int]]:
    combat_by_key: dict[tuple[int, int], dict[str, Any]] = {}
    for r in db_combat_rows:
        key = (int(r["match_id"]), int(r["profile_id"]))
        combat_by_key[key] = r

    pair_by_key: dict[tuple[int, int, int], int] = {}
    for mid, p1, p2, won in db_pairs_2v2:
        a, b = (int(p1), int(p2)) if int(p1) <= int(p2) else (int(p2), int(p1))
        pair_by_key[(int(mid), a, b)] = 1 if int(won or 0) == 1 else 0

    peer_adj: dict[int, float] = {}
    peer_1v1: dict[int, int] = {}

    for pid in all_target_pids:
        entry = cache_by_pid.get(str(pid))
        if not isinstance(entry, dict):
            continue
        for row in entry.get("team_rows") or []:
            if not isinstance(row, list) or len(row) < 8:
                continue
            mid = int(row[0])
            key = (mid, pid)
            if key in combat_by_key:
                continue
            combat_by_key[key] = {
                "match_id": mid,
                "profile_id": pid,
                "mode": str(row[1]),
                "ally_elo_gap": float(row[2]),
                "dmg_vs_ally": float(row[3]),
                "kills_vs_ally": float(row[4]),
                "carried_match": int(row[5]),
                "my_elo": float(row[6]),
                "completion_ts": int(row[7]),
            }
        for pair in entry.get("pairs_2v2") or []:
            if not isinstance(pair, list) or len(pair) < 4:
                continue
            mid, p1, p2, won = int(pair[0]), int(pair[1]), int(pair[2]), int(pair[3])
            a, b = (p1, p2) if p1 <= p2 else (p2, p1)
            pair_by_key.setdefault((mid, a, b), 1 if won == 1 else 0)
        for mk, val in (entry.get("peer_adj") or {}).items():
            if str(mk).isdigit():
                mpid = int(mk)
                fval = float(val or 0.0)
                if fval > peer_adj.get(mpid, 0.0):
                    peer_adj[mpid] = fval
        for mk, val in (entry.get("peer_1v1") or {}).items():
            if str(mk).isdigit():
                mpid = int(mk)
                ival = int(val or 0)
                if ival > peer_1v1.get(mpid, 0):
                    peer_1v1[mpid] = ival

    arranged_pairs = [(p1, p2, won) for (_, p1, p2), won in pair_by_key.items()]
    return list(combat_by_key.values()), arranged_pairs, peer_adj, peer_1v1


def sync_community_deltas(base_dir: Path, *, now_ts: int | None = None) -> dict[str, Any]:
    ref_ts = int(now_ts if now_ts is not None else time.time())
    out_path = base_dir / OUTPUT_FILENAME
    cache_path = base_dir / CACHE_FILENAME
    db_path = base_dir / "ranking_cache.db"

    existing_doc: dict[str, Any] | None = None
    if out_path.is_file():
        try:
            loaded = json.loads(out_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing_doc = loaded
        except Exception as exc:
            logger.warning("Falha ao ler %s existente: %s", OUTPUT_FILENAME, redact_secrets(exc))

    comm_doc = _fetch_remote_br_community()
    if not isinstance(comm_doc, dict):
        raise RuntimeError("Não foi possível baixar br_community.json do Radar.")

    vet_pids, vet_records = _load_veterano_pids_and_records(base_dir)
    players_by_pid: dict[int, dict[str, Any]] = dict(vet_records)

    # 1) Atualiza ao vivo via Relic API todos os jogadores BR ativos (janela 45d, fora Veteranos)
    active_targets = select_target_community_players(
        comm_doc,
        now_ts=ref_ts,
        lookback_days=ACTIVE_LOOKBACK_DAYS,
        exclude_pids=vet_pids,
    )
    active_pid_set = {int(t["profile_id"]) for t in active_targets}
    existing_pids = {
        int(k)
        for k in ((existing_doc or {}).get("by_profile_id") or {}).keys()
        if str(k).isdigit()
    }
    # 2) Consulta ao vivo todos os dormentes/inativos com potencial de calibração (sem depender de snapshot 404)
    dormant_targets = select_dormant_candidate_players(
        comm_doc,
        exclude_pids=vet_pids | active_pid_set,
        existing_pids=existing_pids,
    )
    logger.info(
        "Consultando Relic API ao vivo: %d ativos (<=%dd) + %d dormentes candidatos (excluindo %d Veteranos).",
        len(active_targets),
        ACTIVE_LOOKBACK_DAYS,
        len(dormant_targets),
        len(vet_pids),
    )

    client = RelicRankingClient(min_interval_sec=0.14, timeout_sec=15.0)
    fetched_active = fetch_custom_players_stats(client, active_targets)
    if active_targets and len(fetched_active) < max(10, int(len(active_targets) * 0.15)):
        raise RuntimeError(
            f"Retorno insuficiente da Relic API ({len(fetched_active)} de {len(active_targets)} ativos)."
        )

    fetched_dormant = fetch_custom_players_stats(client, dormant_targets) if dormant_targets else []
    logger.info(
        "Relic API getPersonalStat: %d/%d ativos, %d/%d dormentes retornados.",
        len(fetched_active),
        len(active_targets),
        len(fetched_dormant),
        len(dormant_targets),
    )

    for st in (*fetched_active, *fetched_dormant):
        pid = int(st.get("profile_id") or 0)
        if pid <= 0 or pid in vet_pids:
            continue
        players_by_pid[pid] = _normalize_relic_player(pid, st)

    # Identifica smurfs e estrangeiros suspeitos (mantém smurfs em players_by_pid p/ detecção de carry)
    excluded_from_output: set[int] = set(vet_pids) | set(KNOWN_SMURF_PIDS.keys())
    for pid, rec in players_by_pid.items():
        if _is_smurf_record(pid, rec):
            excluded_from_output.add(pid)
        elif pid not in vet_pids and is_excluded_suspected_foreign_pid(pid):
            excluded_from_output.add(pid)

    # Seleciona TODOS os não-Veteranos calibrados (ativos E inativos!)
    calibrated_community_pids = sorted(
        pid
        for pid, rec in players_by_pid.items()
        if pid not in excluded_from_output and has_calibrated_queue(rec)
    )
    active_cutoff_30d = ref_ts - 30 * 86400
    inactive_pids = {
        pid
        for pid in calibrated_community_pids
        if int((players_by_pid.get(pid) or {}).get("last_match_date") or 0) < active_cutoff_30d
    }
    logger.info(
        "Comunidade BR calibrada total: %d (%d ativos <=30d, %d inativos >30d).",
        len(calibrated_community_pids),
        len(calibrated_community_pids) - len(inactive_pids),
        len(inactive_pids),
    )

    # 3) Telemetria Anti-Carry: seed read-only de ranking_cache.db + cache incremental de históricos Relic
    db_combat_rows, db_pairs_2v2 = _load_db_anticarry_seed(db_path)
    peer_adj_seed, _ = build_peer_elo_hints_from_combat_rows(db_combat_rows)
    _, smurf_elo_map = build_smurf_owner_maps(players_by_pid, peer_adj_elos=peer_adj_seed)

    cache_doc = _load_telemetry_cache(cache_path)
    cache_by_pid: dict[str, Any] = cache_doc["by_pid"]
    fetch_cutoff_ts = ref_ts - ACTIVE_LOOKBACK_DAYS * 86400
    to_fetch = _select_pids_needing_history_fetch(
        calibrated_community_pids,
        players_by_pid,
        cache_by_pid,
        now_ts=ref_ts,
        active_cutoff_ts=fetch_cutoff_ts,
    )
    if to_fetch:
        logger.info(
            "Coletando histórico Automatch recente (Relic API) para %d jogador(es) BR (ativos + inativos)...",
            len(to_fetch),
        )
        ok_cnt = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(_fetch_player_recent_history, to_fetch))
        for pid, history in zip(to_fetch, results):
            if history is None:
                continue
            ok_cnt += 1
            t_rows, p_2v2, p_adj, p_1v1 = extract_history_anticarry_bundle(
                history,
                pid,
                smurf_elo_map=smurf_elo_map,
            )
            cache_by_pid[str(pid)] = {
                "lmd": int((players_by_pid.get(pid) or {}).get("last_match_date") or 0),
                "fetched_at": ref_ts,
                "team_rows": t_rows,
                "pairs_2v2": p_2v2,
                "peer_adj": p_adj,
                "peer_1v1": p_1v1,
            }
        logger.info("Histórico Relic atualizado: %d/%d sucesso(s).", ok_cnt, len(to_fetch))

    # Remove entradas antigas de PIDs que não existem mais ou viraram Veteranos
    valid_cache_keys = {str(pid) for pid in calibrated_community_pids}
    for k in list(cache_by_pid.keys()):
        if k not in valid_cache_keys:
            del cache_by_pid[k]

    cache_doc["schema_version"] = CACHE_SCHEMA_VERSION
    cache_doc["updated_at"] = ref_ts
    atomic_write_text(
        cache_path,
        json.dumps(cache_doc, ensure_ascii=False, separators=(",", ":")) + "\n",
    )

    # 4) Contexto Anti-Carry v4 unificado (mesmo motor de Veteranos e Battlegroups!)
    combined_combat_rows, combined_pairs, extra_peer_adj, extra_peer_1v1 = _collect_combined_anticarry_inputs(
        db_combat_rows=db_combat_rows,
        db_pairs_2v2=db_pairs_2v2,
        cache_by_pid=cache_by_pid,
        all_target_pids=set(calibrated_community_pids),
    )
    carry_context = build_shared_anti_carry_context(
        players_by_pid=players_by_pid,
        combat_rows=combined_combat_rows,
        arranged_pairs=combined_pairs,
        extra_peer_adj_elos=extra_peer_adj,
        extra_peer_1v1_elos=extra_peer_1v1,
    )

    # 5) Calcula Skill Points com Anti-Carry v4 via `compute_unified_skill_ranking` (mesma fórmula oficial!)
    community_player_list = [players_by_pid[pid] for pid in calibrated_community_pids]
    ranked_entries = compute_unified_skill_ranking(
        community_player_list,
        only_custom=False,
        min_games=UNIFIED_MIN_GAMES_PER_QUEUE,
        carry_context=carry_context,
    )

    fresh_entries: dict[int, dict[str, Any]] = {}
    team_n_by_pid: dict[int, int] = {}
    for entry in ranked_entries:
        pid = int(entry["profile_id"])
        sp = float(entry.get("skill_points") or 0.0)
        if pid <= 0 or pid in excluded_from_output or sp <= 0 or sp > MAX_SP_VALUE:
            continue
        fresh_entries[pid] = entry
        cc = carry_context.get(pid) or {}
        team_n_by_pid[pid] = int(cc.get("team_n") or 0)

    # Monta ranking geral Todos BR (ativos <=30d, Veteranos + comunidade, ZERO smurfs)
    all_br_candidates: list[tuple[float, int, int, str, int]] = []
    for pid, entry in fresh_entries.items():
        if pid in inactive_pids or pid in KNOWN_SMURF_PIDS:
            continue
        rec = players_by_pid.get(pid) or {}
        tot_m = int(rec.get("total_wins") or 0) + int(rec.get("total_losses") or 0)
        alias_key = str(rec.get("alias") or entry.get("alias") or "").casefold()
        all_br_candidates.append(
            (-float(entry.get("skill_points") or 0.0), -int(rec.get("max_elo") or entry.get("max_elo") or 0), -tot_m, alias_key, pid)
        )
    for pid in vet_pids:
        if pid in KNOWN_SMURF_PIDS:
            continue
        rec = players_by_pid.get(pid) or {}
        if _is_smurf_record(pid, rec) or rec.get("inactive_fallback"):
            continue
        lmd = int(rec.get("last_match_date") or 0)
        sp_vet = float(rec.get("skill_points") or 0.0)
        if lmd < active_cutoff_30d or sp_vet <= 0 or sp_vet > MAX_SP_VALUE:
            continue
        tot_m = int(rec.get("total_matches") or (int(rec.get("total_wins") or 0) + int(rec.get("total_losses") or 0)))
        alias_key = str(rec.get("alias") or "").casefold()
        all_br_candidates.append((-sp_vet, -int(rec.get("max_elo") or 0), -tot_m, alias_key, pid))
    all_br_candidates.sort()
    all_br_active_ranks: dict[int, int] = {
        row[4]: idx + 1 for idx, row in enumerate(all_br_candidates)
    }

    payload = build_community_deltas_payload(
        existing_doc=existing_doc,
        fresh_stats=fresh_entries,
        now_ts=ref_ts,
        team_n_by_pid=team_n_by_pid,
        inactive_pids=inactive_pids,
        exclude_pids=excluded_from_output,
        all_br_active_ranks=all_br_active_ranks,
    )
    atomic_write_text(
        out_path,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
    )
    relic_stats_payload = build_radar_relic_stats_export(
        players_by_pid,
        calibrated_community_pids,
        now_ts=ref_ts,
    )
    atomic_write_text(
        base_dir / RELIC_STATS_FILENAME,
        json.dumps(relic_stats_payload, ensure_ascii=False, separators=(",", ":")) + "\n",
    )
    changed_cnt = sum(1 for v in payload["by_profile_id"].values() if len(v) >= 3 and v[2] != 0)
    logger.info(
        "Gravado %s e %s: %d calibrados (%d ativos, %d inativos; %d ajustados pelo Anti-Carry v4, %d c/ telemetria, %d c/ delta != 0, base BRT %s).",
        OUTPUT_FILENAME,
        RELIC_STATS_FILENAME,
        payload["total_tracked"],
        payload["active_tracked"],
        payload["inactive_tracked"],
        payload["anti_carry_adjusted_count"],
        payload["telemetry_covered_count"],
        changed_cnt,
        payload["baseline_date_brt"],
    )
    return payload


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    try:
        sync_community_deltas(base_dir)
    except Exception as exc:
        logger.error("Falha na rotina de deltas da comunidade BR: %s", redact_secrets(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
