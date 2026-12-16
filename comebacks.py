#!/usr/bin/env python3
"""Rastreador diário de retornos ao ranking (jogadores que estavam inativos >30d e voltaram a jogar)."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from security import (
    atomic_write_text,
    build_no_redirect_https_opener,
    configure_secure_logging,
    read_bounded_http_body,
    redact_secrets,
    validate_https_endpoint,
)

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.comebacks")

INACTIVE_CUTOFF_DAYS = 30
COMEBACK_BADGE_DAYS = 10
HEARTBEAT_REFRESH_SEC = 20 * 3600
RADAR_COMMUNITY_HOSTS: frozenset[str] = frozenset({"raw.githubusercontent.com"})
RADAR_COMMUNITY_PATH_RE = re.compile(r"^/nigosky/coh3-br-lobby-radar/main/br_community\.json$")
RADAR_COMMUNITY_URL = "https://raw.githubusercontent.com/nigosky/coh3-br-lobby-radar/main/br_community.json"
MAX_COMMUNITY_BYTES = 12 * 1024 * 1024


def _ensure_tracker_table(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS player_activity_tracker (
                profile_id INTEGER PRIMARY KEY,
                last_match_date INTEGER NOT NULL DEFAULT 0,
                was_inactive INTEGER NOT NULL DEFAULT 0,
                prev_last_match_date INTEGER NOT NULL DEFAULT 0,
                returned_at INTEGER NOT NULL DEFAULT 0,
                days_away INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )


def _fetch_remote_br_community() -> dict[str, Any] | None:
    validate_https_endpoint(
        RADAR_COMMUNITY_URL,
        RADAR_COMMUNITY_HOSTS,
        path_prefix="/nigosky/",
        path_regex=RADAR_COMMUNITY_PATH_RE,
    )
    opener = build_no_redirect_https_opener()
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(
                RADAR_COMMUNITY_URL,
                headers={"User-Agent": "CoH3-Brasil-Ranking/1.0", "Accept": "application/json"},
            )
            with opener.open(req, timeout=20) as resp:
                raw = read_bounded_http_body(resp, MAX_COMMUNITY_BYTES)
            parsed = json.loads(raw.decode("utf-8-sig"))
            return parsed if isinstance(parsed, dict) else None
        except Exception as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(attempt * 2)
    if last_exc is not None:
        raise last_exc
    return None


def _load_current_activity(
    base_dir: Path,
    *,
    now_ts: int | None = None,
    fetch_remote: bool = True,
    remote_community: dict[str, Any] | None = None,
) -> tuple[int, dict[int, tuple[int, bool]]]:
    """Lê atividade atual (last_match_date, is_inactive) de Unificado, Steam BR e br_community.json."""
    ref_ts = int(now_ts if now_ts is not None else time.time())
    cutoff_sec = INACTIVE_CUTOFF_DAYS * 86400
    activity: dict[int, tuple[int, bool]] = {}

    # 1. Ranking Unificado BR (Veteranos — possui flag oficial inactive_fallback)
    unified_path = base_dir / "ranking_unificado_br.json"
    if unified_path.is_file():
        try:
            doc = json.loads(unified_path.read_text(encoding="utf-8"))
            ref_ts = max(ref_ts, int(doc.get("updated_at") or 0))
            for row in doc.get("rankings") or []:
                if not isinstance(row, dict):
                    continue
                pid = int(row.get("profile_id") or 0)
                lm = int(row.get("last_match_date") or 0)
                if pid <= 0 or lm <= 0:
                    continue
                is_inact = bool(row.get("inactive_fallback")) or ((ref_ts - lm) > cutoff_sec)
                activity[pid] = (lm, is_inact)
        except Exception as exc:
            logger.warning("Falha ao ler ranking_unificado_br.json: %s", redact_secrets(exc))

    # 2. Roster Steam BR local (fallback adicional para jogadores presentes no catálogo Steam)
    steam_path = base_dir / "jogadores_br_steam.json"
    if steam_path.is_file():
        try:
            sdoc = json.loads(steam_path.read_text(encoding="utf-8"))
            s_ref = max(ref_ts, int(sdoc.get("updated_at") or 0))
            ref_ts = s_ref
            for row in sdoc.get("players") or []:
                if not isinstance(row, dict):
                    continue
                pid = int(row.get("profile_id") or 0)
                lm = int(row.get("last_match_date") or 0)
                if pid <= 0 or lm <= 0:
                    continue
                is_inact = (s_ref - lm) > cutoff_sec
                prev = activity.get(pid)
                if prev is None or lm > prev[0]:
                    activity[pid] = (lm, is_inact)
        except Exception as exc:
            logger.warning("Falha ao ler jogadores_br_steam.json: %s", redact_secrets(exc))

    # 3. Comunidade BR (Radar — cobre todos os 5.200+ BRs ativos e dormentes, atualizado 4x+/dia)
    comm: dict[str, Any] | None = remote_community
    if comm is None and fetch_remote:
        try:
            comm = _fetch_remote_br_community()
        except Exception as exc:
            logger.warning(
                "Falha ao ler br_community.json para rastreio de retornos: %s",
                redact_secrets(exc),
            )

    if isinstance(comm, dict):
        comm_ref = max(ref_ts, int(comm.get("updated_at") or 0))
        ref_ts = comm_ref
        for bucket_name in ("players", "dormant_players"):
            bucket = comm.get(bucket_name)
            entries = (
                bucket.values()
                if isinstance(bucket, dict)
                else (bucket if isinstance(bucket, list) else [])
            )
            for row in entries:
                if not isinstance(row, dict):
                    continue
                pid = int(row.get("profile_id") or 0)
                lm = int(row.get("last_match_date") or 0)
                if pid <= 0 or lm <= 0:
                    continue
                is_inact = (comm_ref - lm) > cutoff_sec
                prev = activity.get(pid)
                if prev is None or lm > prev[0]:
                    activity[pid] = (lm, is_inact)

    return ref_ts, activity


def sync_ranking_comebacks(
    base_dir: Path,
    *,
    now_ts: int | None = None,
    fetch_remote: bool = True,
    remote_community: dict[str, Any] | None = None,
) -> int:
    """Atualiza player_activity_tracker em ranking_cache.db e exporta ranking_comebacks_br.json."""
    db_path = base_dir / "ranking_cache.db"
    out_path = base_dir / "ranking_comebacks_br.json"
    if db_path.is_symlink():
        raise RuntimeError(f"Caminho SQLite inválido (symlink): {db_path}")
    if out_path.is_symlink():
        raise RuntimeError(f"Caminho JSON inválido (symlink): {out_path}")

    ref_ts, current = _load_current_activity(
        base_dir,
        now_ts=now_ts,
        fetch_remote=fetch_remote,
        remote_community=remote_community,
    )
    if not current:
        logger.warning("Nenhum dado de atividade disponível; preservando ranking_comebacks_br.json.")
        return 0

    existing_json_doc: dict[str, Any] | None = None
    if out_path.is_file():
        try:
            loaded = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_json_doc = loaded
        except Exception as exc:
            logger.warning("Falha ao ler ranking_comebacks_br.json atual: %s", redact_secrets(exc))

    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_tracker_table(conn)

        # Seed inicial a partir de ranking_comebacks_br.json se a tabela ainda estiver vazia
        existing_count = int(conn.execute("SELECT COUNT(*) FROM player_activity_tracker").fetchone()[0])
        seed_map: dict[int, dict[str, int]] = {}
        if existing_count == 0 and existing_json_doc is not None:
            raw_by_pid = existing_json_doc.get("by_profile_id")
            if isinstance(raw_by_pid, dict):
                for k, v in raw_by_pid.items():
                    if isinstance(v, dict) and str(k).isdigit():
                        pid = int(k)
                        seed_map[pid] = {
                            "returned_at": max(0, int(v.get("returned_at") or 0)),
                            "prev_last_match_date": max(0, int(v.get("prev_last_match_date") or 0)),
                            "days_away": max(0, int(v.get("days_away") or 0)),
                        }

        prev_rows: dict[int, dict[str, int]] = {}
        for row in conn.execute(
            "SELECT profile_id, last_match_date, was_inactive, prev_last_match_date, returned_at, days_away FROM player_activity_tracker"
        ):
            prev_rows[int(row["profile_id"])] = {
                "last_match_date": int(row["last_match_date"]),
                "was_inactive": int(row["was_inactive"]),
                "prev_last_match_date": int(row["prev_last_match_date"]),
                "returned_at": int(row["returned_at"]),
                "days_away": int(row["days_away"]),
            }

        upserts: list[tuple[int, int, int, int, int, int, int]] = []
        active_comebacks: dict[str, dict[str, int]] = {}
        window_sec = COMEBACK_BADGE_DAYS * 86400
        cutoff_sec = INACTIVE_CUTOFF_DAYS * 86400

        for pid, (lm, is_inact) in current.items():
            prev = prev_rows.get(pid)
            was_inact_int = 1 if is_inact else 0
            if prev is None:
                seed = seed_map.get(pid)
                if (
                    seed
                    and not is_inact
                    and seed["returned_at"] > 0
                    and (ref_ts - seed["returned_at"]) <= window_sec
                ):
                    returned_at = seed["returned_at"]
                    prev_lm = seed["prev_last_match_date"]
                    days_away = max(INACTIVE_CUTOFF_DAYS, seed["days_away"])
                else:
                    returned_at = 0
                    prev_lm = lm
                    days_away = 0
            else:
                prev_lm_recorded = prev["last_match_date"]
                prev_was_inact = bool(prev["was_inactive"])
                returned_at = prev["returned_at"]
                prev_lm = prev["prev_last_match_date"]
                days_away = prev["days_away"]

                if is_inact:
                    # Voltou a ficar inativo (>30d): limpa aviso anterior
                    returned_at = 0
                    days_away = 0
                    prev_lm = lm
                else:
                    gap_sec = lm - prev_lm_recorded
                    if (prev_was_inact and lm > prev_lm_recorded) or (
                        prev_lm_recorded > 0 and gap_sec >= cutoff_sec
                    ):
                        returned_at = lm
                        prev_lm = prev_lm_recorded
                        days_away = (
                            max(INACTIVE_CUTOFF_DAYS, int(gap_sec // 86400))
                            if prev_lm_recorded > 0
                            else INACTIVE_CUTOFF_DAYS
                        )

            state_changed = (
                prev is None
                or prev["last_match_date"] != lm
                or prev["was_inactive"] != was_inact_int
                or prev["prev_last_match_date"] != prev_lm
                or prev["returned_at"] != returned_at
                or prev["days_away"] != days_away
            )
            if state_changed:
                upserts.append((pid, lm, was_inact_int, prev_lm, returned_at, days_away, ref_ts))

            if (
                not is_inact
                and returned_at > 0
                and days_away >= INACTIVE_CUTOFF_DAYS
                and (ref_ts - returned_at) <= window_sec
            ):
                active_comebacks[str(pid)] = {
                    "returned_at": returned_at,
                    "prev_last_match_date": prev_lm,
                    "days_away": days_away,
                }

        if upserts:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO player_activity_tracker (
                        profile_id, last_match_date, was_inactive, prev_last_match_date, returned_at, days_away, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id) DO UPDATE SET
                        last_match_date = excluded.last_match_date,
                        was_inactive = excluded.was_inactive,
                        prev_last_match_date = excluded.prev_last_match_date,
                        returned_at = excluded.returned_at,
                        days_away = excluded.days_away,
                        updated_at = excluded.updated_at
                    """,
                    upserts,
                )

        # Se br_community.json falhou temporariamente, preserva retornos ativos já rastreados no DB
        # que não estavam no recorte local (evita apagar retornos da comunidade em oscilações de rede).
        for pid, prev in prev_rows.items():
            if pid in current:
                continue
            prev_inact = bool(prev["was_inactive"])
            prev_ret = prev["returned_at"]
            prev_days = prev["days_away"]
            if (
                not prev_inact
                and prev_ret > 0
                and prev_days >= INACTIVE_CUTOFF_DAYS
                and (ref_ts - prev_ret) <= window_sec
            ):
                active_comebacks[str(pid)] = {
                    "returned_at": prev_ret,
                    "prev_last_match_date": prev["prev_last_match_date"],
                    "days_away": prev_days,
                }
    finally:
        conn.close()

    sorted_comebacks = dict(sorted(active_comebacks.items(), key=lambda kv: int(kv[0])))
    prev_by_pid = (
        existing_json_doc.get("by_profile_id")
        if isinstance(existing_json_doc, dict)
        else None
    )
    prev_updated_at = (
        int(existing_json_doc.get("updated_at") or 0)
        if isinstance(existing_json_doc, dict)
        else 0
    )
    needs_write = (
        existing_json_doc is None
        or prev_by_pid != sorted_comebacks
        or (ref_ts - prev_updated_at) >= HEARTBEAT_REFRESH_SEC
    )

    if needs_write:
        payload: dict[str, Any] = {
            "updated_at": ref_ts,
            "cutoff_days": INACTIVE_CUTOFF_DAYS,
            "badge_window_days": COMEBACK_BADGE_DAYS,
            "total_returning": len(sorted_comebacks),
            "by_profile_id": sorted_comebacks,
        }
        atomic_write_text(
            out_path,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        )
        logger.info(
            "Catálogo de retornos atualizado: %d rastreados (%d alterados no DB), %d retornaram nos últimos %d dias.",
            len(current),
            len(upserts),
            len(sorted_comebacks),
            COMEBACK_BADGE_DAYS,
        )
    else:
        logger.info(
            "Catálogo de retornos sem alterações: %d rastreados (%d alterados no DB), %d retornos ativos.",
            len(current),
            len(upserts),
            len(sorted_comebacks),
        )
    return 0


def main() -> int:
    return sync_ranking_comebacks(Path(__file__).resolve().parent)


if __name__ == "__main__":
    sys.exit(main())
