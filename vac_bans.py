#!/usr/bin/env python3
"""Coletor diário de registros VAC Bans (Steam Web API GetPlayerBans/v1) para o ecossistema CoH3 Brasil."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from roster import (
    CORE_BR_ROSTER,
    MANUAL_OTHER_BR_ALIASES,
    STEAM_ID64_VALID_RE,
    refresh_core_br_roster,
)
from security import (
    atomic_write_text,
    build_no_redirect_https_opener,
    configure_secure_logging,
    read_bounded_http_body,
    redact_secrets,
    validate_https_endpoint,
)

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.vac_bans")

STEAM_API_HOSTS: frozenset[str] = frozenset({"api.steampowered.com"})
STEAM_BANS_PATH_RE = re.compile(r"^/ISteamUser/GetPlayerBans/v1/?$")
RADAR_COMMUNITY_HOSTS: frozenset[str] = frozenset({"raw.githubusercontent.com"})
RADAR_COMMUNITY_PATH_RE = re.compile(r"^/nigosky/coh3-br-lobby-radar/main/br_community\.json$")
RADAR_COMMUNITY_URL = "https://raw.githubusercontent.com/nigosky/coh3-br-lobby-radar/main/br_community.json"

MAX_BANS_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_COMMUNITY_BYTES = 12 * 1024 * 1024
BATCH_SIZE = 100


def _collect_steam_ids(base_dir: Path, opener: urllib.request.OpenerDirector) -> list[str]:
    """Reúne todos os SteamID64 brasileiros conhecidos (roster + steam snapshot + comunidade BR)."""
    seen: set[str] = set()
    ordered: list[str] = []

    def add_sid(raw: Any) -> None:
        sid = str(raw or "").strip()
        if STEAM_ID64_VALID_RE.fullmatch(sid) and sid not in seen:
            seen.add(sid)
            ordered.append(sid)

    try:
        refresh_core_br_roster()
    except Exception as exc:
        logger.warning("Fallback para roster local ao coletar VAC Bans: %s", redact_secrets(exc))

    for row in CORE_BR_ROSTER:
        add_sid(row.get("steam_id"))
    for row in MANUAL_OTHER_BR_ALIASES:
        add_sid(row.get("steam_id"))

    steam_json_path = base_dir / "jogadores_br_steam.json"
    if steam_json_path.is_file():
        try:
            doc = json.loads(steam_json_path.read_text(encoding="utf-8"))
            for row in doc.get("players") or []:
                if isinstance(row, dict):
                    add_sid(row.get("steam_id"))
        except Exception as exc:
            logger.warning("Falha ao ler jogadores_br_steam.json: %s", redact_secrets(exc))

    try:
        validate_https_endpoint(
            RADAR_COMMUNITY_URL,
            RADAR_COMMUNITY_HOSTS,
            path_prefix="/nigosky/",
            path_regex=RADAR_COMMUNITY_PATH_RE,
        )
        req = urllib.request.Request(
            RADAR_COMMUNITY_URL,
            headers={"User-Agent": "CoH3-Brasil-Ranking/1.0", "Accept": "application/json"},
        )
        with opener.open(req, timeout=20) as resp:
            raw = read_bounded_http_body(resp, MAX_COMMUNITY_BYTES)
        comm = json.loads(raw.decode("utf-8"))
        for bucket_name in ("players", "dormant_players"):
            bucket = comm.get(bucket_name)
            entries = bucket.values() if isinstance(bucket, dict) else (bucket if isinstance(bucket, list) else [])
            for row in entries:
                if isinstance(row, dict):
                    add_sid(row.get("steam_id"))
    except Exception as exc:
        logger.warning("Falha ao ler br_community.json para catálogo VAC: %s", redact_secrets(exc))

    return ordered


def fetch_vac_bans_batch(
    steam_ids: list[str],
    api_key: str,
    opener: urllib.request.OpenerDirector,
) -> dict[str, dict[str, int]]:
    """Consulta até 100 SteamIDs via ISteamUser/GetPlayerBans/v1."""
    clean_ids = [s for s in steam_ids if STEAM_ID64_VALID_RE.fullmatch(s)][:BATCH_SIZE]
    if not clean_ids or not api_key:
        return {}

    query = urllib.parse.urlencode({"key": api_key, "steamids": ",".join(clean_ids)})
    url = f"https://api.steampowered.com/ISteamUser/GetPlayerBans/v1/?{query}"
    validate_https_endpoint(
        url,
        STEAM_API_HOSTS,
        path_prefix="/ISteamUser/",
        path_regex=STEAM_BANS_PATH_RE,
    )

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "CoH3-Brasil-Ranking/1.0", "Accept": "application/json"},
    )
    with opener.open(req, timeout=18) as resp:
        raw = read_bounded_http_body(resp, MAX_BANS_RESPONSE_BYTES)

    payload = json.loads(raw.decode("utf-8"))
    players = payload.get("players") if isinstance(payload, dict) else None
    if not isinstance(players, list):
        return {}

    out: dict[str, dict[str, int]] = {}
    for row in players:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("SteamId") or "").strip()
        if not STEAM_ID64_VALID_RE.fullmatch(sid):
            continue
        vac_count = max(0, int(row.get("NumberOfVACBans") or 0))
        if row.get("VACBanned") is True and vac_count == 0:
            vac_count = 1
        game_count = max(0, int(row.get("NumberOfGameBans") or 0))
        days_since = max(0, int(row.get("DaysSinceLastBan") or 0)) if (vac_count > 0 or game_count > 0) else 0
        out[sid] = {
            "vac_bans": vac_count,
            "game_bans": game_count,
            "days_since_last_ban": days_since,
        }
    return out


def sync_vac_bans(base_dir: Path, api_key: str) -> int:
    """Atualiza vac_bans_br.json de forma atômica preservando registros já catalogados em caso de falha parcial."""
    out_path = base_dir / "vac_bans_br.json"
    existing_by_sid: dict[str, dict[str, int]] = {}
    if out_path.is_file():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8-sig"))
            raw_map = prev.get("by_steam_id") if isinstance(prev, dict) else None
            if isinstance(raw_map, dict):
                for sid, rec in raw_map.items():
                    if STEAM_ID64_VALID_RE.fullmatch(str(sid)) and isinstance(rec, dict):
                        existing_by_sid[str(sid)] = {
                            "vac_bans": max(0, int(rec.get("vac_bans") or 0)),
                            "game_bans": max(0, int(rec.get("game_bans") or 0)),
                            "days_since_last_ban": max(0, int(rec.get("days_since_last_ban") or 0)),
                        }
        except Exception as exc:
            logger.warning("Não foi possível ler vac_bans_br.json anterior: %s", redact_secrets(exc))

    if not api_key:
        logger.info("STEAM_WEB_API_KEY ausente; mantendo vac_bans_br.json existente (%d perfis).", len(existing_by_sid))
        return 0

    opener = build_no_redirect_https_opener()
    all_sids = _collect_steam_ids(base_dir, opener)
    if not all_sids:
        logger.warning("Nenhum SteamID brasileiro encontrado para verificação VAC.")
        return 0

    merged = dict(existing_by_sid)
    fetched = 0
    failed_batches = 0
    for idx in range(0, len(all_sids), BATCH_SIZE):
        chunk = all_sids[idx : idx + BATCH_SIZE]
        if idx > 0:
            time.sleep(0.25)
        try:
            batch_res = fetch_vac_bans_batch(chunk, api_key, opener)
            merged.update(batch_res)
            fetched += len(batch_res)
        except Exception as exc:
            failed_batches += 1
            logger.warning("Falha no lote VAC %d..%d: %s", idx, idx + len(chunk), redact_secrets(exc))

    if fetched == 0 and existing_by_sid:
        logger.warning("Nenhum perfil atualizado da Steam Web API; preservando catálogo anterior.")
        return 0

    total_with_vac = sum(1 for r in merged.values() if int(r.get("vac_bans") or 0) > 0)
    payload: dict[str, Any] = {
        "updated_at": int(time.time()),
        "source": "steam_web_api_getplayerbans_v1",
        "total_checked": len(merged),
        "total_with_vac": total_with_vac,
        "by_steam_id": dict(sorted(merged.items())),
    }
    atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    logger.info(
        "Catálogo VAC Bans atualizado: %d/%d consultados, %d total catalogados (%d com VAC Ban, %d lotes com erro).",
        fetched,
        len(all_sids),
        len(merged),
        total_with_vac,
        failed_batches,
    )
    return 0


def main() -> int:
    api_key = os.environ.get("STEAM_WEB_API_KEY", "").strip()
    return sync_vac_bans(Path(__file__).resolve().parent, api_key)


if __name__ == "__main__":
    sys.exit(main())
