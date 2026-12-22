#!/usr/bin/env python3
"""Rotina diária de Skill Points e deltas (vs. dia BRT anterior) para toda a comunidade BR ativa."""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from comebacks import _fetch_remote_br_community
from relic_ranking import (
    UNIFIED_BASE_ELO,
    UNIFIED_MIN_GAMES_PER_QUEUE,
    UNIFIED_MODES_ORDER,
    UNIFIED_MODE_WEIGHTS,
    UNIFIED_SECONDARY_BONUS_RATE,
    RelicRankingClient,
    fetch_custom_players_stats,
)
from roster import extract_steam_id
from security import (
    atomic_write_text,
    configure_secure_logging,
    redact_secrets,
)

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.community_deltas")

_BRT_TZ = timezone(timedelta(hours=-3))
ACTIVE_LOOKBACK_DAYS = 45
OUTPUT_FILENAME = "community_sp_deltas_br.json"
MAX_SP_VALUE = 6000
MAX_ELO_VALUE = 3500


def _brt_date_str(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(int(ts), tz=_BRT_TZ).strftime("%Y-%m-%d")


def compute_player_mode_elos_and_sp(
    player_stat: dict[str, Any],
    *,
    min_games: int = UNIFIED_MIN_GAMES_PER_QUEUE,
) -> tuple[int, dict[str, int]]:
    """Calcula Skill Points (fórmula oficial sem Anti-Carry) e melhor ELO calibrado por modo."""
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


def build_community_deltas_payload(
    *,
    existing_doc: dict[str, Any] | None,
    fresh_stats: dict[int, tuple[int, dict[str, int]]],
    now_ts: int,
) -> dict[str, Any]:
    """Combina o snapshot anterior com a varredura atual preservando a base diária BRT.

    Formato compacto de cada entrada em `by_profile_id`:
      [curr_sp, prev_sp, delta_sp, elo_1v1, elo_2v2, elo_3v3, elo_4v4]
    """
    today_brt = _brt_date_str(now_ts)
    prev_by_pid: dict[str, list[int]] = {}
    prev_date_brt = ""
    prev_updated_at = 0
    saved_baseline_ts = 0
    saved_baseline_date = ""

    if isinstance(existing_doc, dict):
        prev_date_brt = str(existing_doc.get("date_brt") or "")
        prev_updated_at = int(existing_doc.get("updated_at") or 0)
        saved_baseline_ts = int(existing_doc.get("baseline_updated_at") or 0)
        saved_baseline_date = str(existing_doc.get("baseline_date_brt") or "")
        raw_map = existing_doc.get("by_profile_id")
        if isinstance(raw_map, dict):
            for k, val in raw_map.items():
                if not str(k).isdigit() or not isinstance(val, list) or len(val) < 3:
                    continue
                try:
                    prev_by_pid[str(k)] = [int(v) for v in val[:7]]
                except (TypeError, ValueError):
                    continue

    if prev_by_pid and prev_date_brt and prev_date_brt != today_brt:
        # Novo dia BRT: promove o fechamento anterior para base de comparação
        baseline_updated_at = prev_updated_at
        baseline_date_brt = prev_date_brt
        is_new_day = True
    elif prev_by_pid and prev_date_brt == today_brt:
        # Mesmo dia BRT: preserva a base já fixada (execuções de backup/manuais)
        baseline_updated_at = saved_baseline_ts or now_ts
        baseline_date_brt = saved_baseline_date or today_brt
        is_new_day = False
    else:
        # Primeiro seed: sem histórico prévio ainda (deltas = 0 até a próxima virada BRT)
        baseline_updated_at = now_ts
        baseline_date_brt = today_brt
        is_new_day = False

    out_map: dict[str, list[int]] = {}

    for pid, (curr_sp, mode_elos) in sorted(fresh_stats.items()):
        pid_key = str(pid)
        prev_entry = prev_by_pid.get(pid_key)
        if prev_entry is not None:
            prev_sp = prev_entry[0] if is_new_day else prev_entry[1]
        else:
            prev_sp = curr_sp
        delta_sp = int(curr_sp - prev_sp)
        out_map[pid_key] = [
            int(curr_sp),
            int(prev_sp),
            delta_sp,
            int(mode_elos.get("1v1", 0)),
            int(mode_elos.get("2v2", 0)),
            int(mode_elos.get("3v3", 0)),
            int(mode_elos.get("4v4", 0)),
        ]

    # Resiliência: mantém entradas antigas se o lote de rede falhou pontualmente no mesmo ciclo
    for pid_key, prev_entry in prev_by_pid.items():
        if pid_key not in out_map and len(prev_entry) >= 7:
            # Só preserva se não tivemos uma falha catastrófica total (aqui apenas mantém se já existia)
            out_map[pid_key] = list(prev_entry)

    return {
        "updated_at": int(now_ts),
        "date_brt": today_brt,
        "baseline_updated_at": int(baseline_updated_at),
        "baseline_date_brt": baseline_date_brt,
        "lookback_days": ACTIVE_LOOKBACK_DAYS,
        "total_tracked": len(out_map),
        "by_profile_id": dict(sorted(out_map.items(), key=lambda kv: int(kv[0]))),
    }


def _load_veterano_pids(base_dir: Path) -> set[int]:
    pids: set[int] = set()
    unified_path = base_dir / "ranking_unificado_br.json"
    if not unified_path.is_file():
        return pids
    try:
        doc = json.loads(unified_path.read_text(encoding="utf-8-sig"))
        for row in doc.get("rankings") or []:
            if isinstance(row, dict) and row.get("profile_id"):
                pids.add(int(row["profile_id"]))
    except Exception:
        pass
    return pids


def sync_community_deltas(base_dir: Path, *, now_ts: int | None = None) -> dict[str, Any]:
    ref_ts = int(now_ts if now_ts is not None else time.time())
    out_path = base_dir / OUTPUT_FILENAME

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

    vet_pids = _load_veterano_pids(base_dir)
    targets = select_target_community_players(
        comm_doc,
        now_ts=ref_ts,
        lookback_days=ACTIVE_LOOKBACK_DAYS,
        exclude_pids=vet_pids,
    )
    logger.info(
        "Consultando Relic API para %d jogadores BR ativos (janela %dd, excluindo %d Veteranos já cobertos).",
        len(targets),
        ACTIVE_LOOKBACK_DAYS,
        len(vet_pids),
    )

    client = RelicRankingClient(min_interval_sec=0.14, timeout_sec=15.0)
    fetched_list = fetch_custom_players_stats(client, targets)

    fresh_stats: dict[int, tuple[int, dict[str, int]]] = {}
    for st in fetched_list:
        pid = int(st.get("profile_id") or 0)
        if pid <= 0:
            continue
        sp, mode_elos = compute_player_mode_elos_and_sp(st)
        if sp > 0:
            fresh_stats[pid] = (sp, mode_elos)

    # Evita sobrescrever com base vazia caso a API da Relic caia completamente
    if targets and len(fresh_stats) < max(10, int(len(targets) * 0.15)):
        raise RuntimeError(
            f"Retorno insuficiente da Relic API ({len(fresh_stats)} calibrados de {len(targets)} alvos)."
        )

    payload = build_community_deltas_payload(
        existing_doc=existing_doc,
        fresh_stats=fresh_stats,
        now_ts=ref_ts,
    )
    atomic_write_text(
        out_path,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
    )
    changed_cnt = sum(1 for v in payload["by_profile_id"].values() if len(v) >= 3 and v[2] != 0)
    logger.info(
        "Gravado %s: %d calibrados (%d com delta != 0, base BRT %s).",
        OUTPUT_FILENAME,
        payload["total_tracked"],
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
