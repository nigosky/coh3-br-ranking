#!/usr/bin/env python3
"""Coletor diário de registros VAC Bans (Steam Web API + fallback XML público) para o ecossistema CoH3 Brasil."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import sys
import threading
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
    create_hardened_ssl_context,
    read_bounded_http_body,
    redact_secrets,
    validate_https_endpoint,
)

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.vac_bans")

STEAM_API_HOSTS: frozenset[str] = frozenset({"api.steampowered.com"})
STEAM_BANS_PATH_RE = re.compile(r"^/ISteamUser/GetPlayerBans/v1/?$")
STEAM_COMMUNITY_HOSTS: frozenset[str] = frozenset({"steamcommunity.com"})
STEAM_PROFILE_PATH_RE = re.compile(r"^/profiles/7656119\d{10}/?$")
RADAR_COMMUNITY_HOSTS: frozenset[str] = frozenset({"raw.githubusercontent.com"})
RADAR_COMMUNITY_PATH_RE = re.compile(r"^/nigosky/coh3-br-lobby-radar/main/br_community\.json$")
RADAR_COMMUNITY_URL = "https://raw.githubusercontent.com/nigosky/coh3-br-lobby-radar/main/br_community.json"

MAX_BANS_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_COMMUNITY_BYTES = 12 * 1024 * 1024
MAX_STEAM_XML_BYTES = 256 * 1024
MAX_STEAM_HTML_BYTES = 512 * 1024
BATCH_SIZE = 100
XML_FALLBACK_MAX_PER_RUN = 700
XML_FALLBACK_WORKERS = 6
ACTIVE_DAYS_CUTOFF = 30

_VAC_XML_TAG_RE = re.compile(r"<vacBanned>\s*([01])\s*</vacBanned>", re.IGNORECASE)
_VAC_HTML_COUNT_RE = re.compile(r"(\d+)\s+VAC\s+ban(?:\(s\)|s)?\s+on\s+record", re.IGNORECASE)
_VAC_HTML_MULTI_RE = re.compile(r"Multiple\s+VAC\s+bans\s+on\s+record", re.IGNORECASE)
_GAME_HTML_COUNT_RE = re.compile(r"(\d+)\s+game\s+ban(?:\(s\)|s)?\s+on\s+record", re.IGNORECASE)
_DAYS_HTML_RE = re.compile(r"(\d+)\s+day(?:\(s\)|s)?\s+since\s+last\s+ban", re.IGNORECASE)


class _SteamProfileRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Permite até 3 redirecionamentos exclusivamente dentro de https://steamcommunity.com/(id|profiles)/."""

    max_redirections = 3

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        try:
            parsed = validate_https_endpoint(newurl, STEAM_COMMUNITY_HOSTS)
        except ValueError as exc:
            raise urllib.error.HTTPError(req.full_url, code, f"Redirect Steam bloqueado: {exc}", headers, fp) from None
        if not (parsed.path.startswith("/id/") or parsed.path.startswith("/profiles/")):
            raise urllib.error.HTTPError(req.full_url, code, "Caminho de redirect Steam não autorizado", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_THREAD_LOCAL = threading.local()


def _get_thread_steam_opener() -> urllib.request.OpenerDirector:
    opener = getattr(_THREAD_LOCAL, "steam_opener", None)
    if opener is None:
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=create_hardened_ssl_context()),
            _SteamProfileRedirectHandler(),
        )
        _THREAD_LOCAL.steam_opener = opener
    return opener


def _collect_steam_ids(base_dir: Path, opener: urllib.request.OpenerDirector) -> list[str]:
    """Reúne SteamID64 brasileiros priorizando Veteranos, ativos (<=30d) por ELO e depois dormentes."""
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

    # 1. Veteranos & monitorados (prioridade máxima)
    for row in CORE_BR_ROSTER:
        add_sid(row.get("steam_id"))
    for row in MANUAL_OTHER_BR_ALIASES:
        add_sid(row.get("steam_id"))

    # 2. Comunidade BR (ativos <=30d ordenados por ELO primeiro, depois demais)
    dormant_sids: list[str] = []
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
        comm = json.loads(raw.decode("utf-8-sig"))
        ref_ts = max(int(time.time()), int(comm.get("updated_at") or 0))
        cutoff_sec = ACTIVE_DAYS_CUTOFF * 86400

        active_rows: list[tuple[int, str]] = []
        inactive_rows: list[tuple[int, str]] = []
        for bucket_name in ("players", "dormant_players"):
            bucket = comm.get(bucket_name)
            entries = bucket.values() if isinstance(bucket, dict) else (bucket if isinstance(bucket, list) else [])
            for row in entries:
                if not isinstance(row, dict):
                    continue
                sid = str(row.get("steam_id") or "").strip()
                if not STEAM_ID64_VALID_RE.fullmatch(sid):
                    continue
                lm = int(row.get("last_match_date") or 0)
                elo = int(row.get("max_elo") or 0)
                if lm > 0 and (ref_ts - lm) <= cutoff_sec:
                    active_rows.append((elo, sid))
                else:
                    inactive_rows.append((elo, sid))

        active_rows.sort(key=lambda item: -item[0])
        inactive_rows.sort(key=lambda item: -item[0])
        for _, sid in active_rows:
            add_sid(sid)
        for _, sid in inactive_rows:
            dormant_sids.append(sid)
    except Exception as exc:
        logger.warning("Falha ao ler br_community.json para catálogo VAC: %s", redact_secrets(exc))

    # 3. Roster Steam BR local
    steam_json_path = base_dir / "jogadores_br_steam.json"
    if steam_json_path.is_file():
        try:
            doc = json.loads(steam_json_path.read_text(encoding="utf-8-sig"))
            for row in doc.get("players") or []:
                if isinstance(row, dict):
                    add_sid(row.get("steam_id"))
        except Exception as exc:
            logger.warning("Falha ao ler jogadores_br_steam.json: %s", redact_secrets(exc))

    # 4. Dormentes por último (cobertura incremental sem atrasar ativos)
    for sid in dormant_sids:
        add_sid(sid)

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


def fetch_vac_ban_via_public_xml(sid: str) -> tuple[str, dict[str, int] | None, bool]:
    """Fallback sem chave: consulta ?xml=1 (detecta VACs de qualquer idade) e enriquece positivos via HTML."""
    if not STEAM_ID64_VALID_RE.fullmatch(sid):
        return sid, None, False

    xml_url = f"https://steamcommunity.com/profiles/{sid}/?xml=1"
    validate_https_endpoint(
        xml_url,
        STEAM_COMMUNITY_HOSTS,
        path_prefix="/profiles/",
        path_regex=STEAM_PROFILE_PATH_RE,
    )
    opener = _get_thread_steam_opener()
    req = urllib.request.Request(
        xml_url,
        headers={"User-Agent": "CoH3-Brasil-Ranking/1.0", "Accept": "application/xml,text/xml"},
    )
    try:
        with opener.open(req, timeout=10) as resp:
            xml_text = read_bounded_http_body(resp, MAX_STEAM_XML_BYTES).decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        return sid, None, exc.code in (403, 429)
    except Exception:
        return sid, None, False

    m = _VAC_XML_TAG_RE.search(xml_text)
    if not m:
        return sid, None, False

    vac_flag = int(m.group(1))
    if vac_flag == 0:
        return sid, {"vac_bans": 0, "game_bans": 0, "days_since_last_ban": 0}, False

    # Positivo no XML (<vacBanned>1</vacBanned>): tenta detalhar contagem e dias no perfil HTML inglês
    vac_count = 1
    game_count = 0
    days_since = 0
    html_url = f"https://steamcommunity.com/profiles/{sid}/?l=english"
    try:
        validate_https_endpoint(
            html_url,
            STEAM_COMMUNITY_HOSTS,
            path_prefix="/profiles/",
            path_regex=STEAM_PROFILE_PATH_RE,
        )
        hreq = urllib.request.Request(
            html_url,
            headers={"User-Agent": "CoH3-Brasil-Ranking/1.0", "Accept": "text/html"},
        )
        with opener.open(hreq, timeout=10) as hresp:
            html_text = read_bounded_http_body(hresp, MAX_STEAM_HTML_BYTES).decode("utf-8", errors="ignore")
        mc = _VAC_HTML_COUNT_RE.search(html_text)
        if mc:
            vac_count = max(1, int(mc.group(1)))
        elif _VAC_HTML_MULTI_RE.search(html_text):
            vac_count = 2
        mg = _GAME_HTML_COUNT_RE.search(html_text)
        if mg:
            game_count = max(0, int(mg.group(1)))
        md = _DAYS_HTML_RE.search(html_text)
        if md:
            days_since = max(0, int(md.group(1)))
    except Exception:
        pass

    return sid, {"vac_bans": vac_count, "game_bans": game_count, "days_since_last_ban": days_since}, False


def _sync_via_xml_fallback(
    all_sids: list[str],
    existing_by_sid: dict[str, dict[str, int]],
    max_per_run: int = XML_FALLBACK_MAX_PER_RUN,
) -> tuple[dict[str, dict[str, int]], int]:
    """Preenche incrementalmente todos os SteamIDs ainda não catalogados (ativos primeiro) via Steam XML."""
    unchecked = [sid for sid in all_sids if sid not in existing_by_sid]
    targets = unchecked[:max_per_run]
    if not targets:
        # Todos os SteamIDs já catalogados: revalida até 150 ativos principais por ciclo
        targets = all_sids[:150]

    merged = dict(existing_by_sid)
    fetched = 0
    rate_limited = 0
    stop_event = threading.Event()

    def _worker(sid: str) -> tuple[str, dict[str, int] | None, bool]:
        if stop_event.is_set():
            return sid, None, False
        return fetch_vac_ban_via_public_xml(sid)

    with concurrent.futures.ThreadPoolExecutor(max_workers=XML_FALLBACK_WORKERS) as pool:
        for sid, rec, was_rl in pool.map(_worker, targets):
            if was_rl:
                rate_limited += 1
                if rate_limited >= 8:
                    stop_event.set()
                continue
            if rec is not None:
                merged[sid] = rec
                fetched += 1

    if rate_limited:
        logger.warning("Steam XML sinalizou rate-limit em %d perfis; preservando %d coletados.", rate_limited, fetched)
    return merged, fetched


def sync_vac_bans(base_dir: Path, api_key: str) -> int:
    """Atualiza vac_bans_br.json de forma atômica preservando registros já catalogados em caso de falha parcial."""
    out_path = base_dir / "vac_bans_br.json"
    if out_path.is_symlink():
        raise RuntimeError(f"Caminho JSON inválido (symlink): {out_path}")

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

    opener = build_no_redirect_https_opener()
    all_sids = _collect_steam_ids(base_dir, opener)
    if not all_sids:
        logger.warning("Nenhum SteamID brasileiro encontrado para verificação VAC.")
        return 0

    source_name = "steam_web_api_getplayerbans_v1"
    failed_batches = 0
    if api_key:
        merged = dict(existing_by_sid)
        fetched = 0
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
    else:
        source_name = "steam_xml_and_public_profile"
        logger.info("STEAM_WEB_API_KEY ausente; executando fallback incremental via Steam XML público.")
        merged, fetched = _sync_via_xml_fallback(all_sids, existing_by_sid)

    if fetched == 0 and existing_by_sid:
        logger.warning("Nenhum perfil atualizado da Steam; preservando catálogo anterior.")
        return 0

    total_with_vac = sum(1 for r in merged.values() if int(r.get("vac_bans") or 0) > 0)
    payload: dict[str, Any] = {
        "updated_at": int(time.time()),
        "source": source_name,
        "total_checked": len(merged),
        "total_with_vac": total_with_vac,
        "by_steam_id": dict(sorted(merged.items())),
    }
    atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    logger.info(
        "Catálogo VAC Bans atualizado (%s): %d consultados neste ciclo, %d/%d total catalogados (%d com VAC Ban, %d lotes com erro).",
        source_name,
        fetched,
        len(merged),
        len(all_sids),
        total_with_vac,
        failed_batches,
    )
    return 0


def main() -> int:
    api_key = os.environ.get("STEAM_WEB_API_KEY", "").strip()
    return sync_vac_bans(Path(__file__).resolve().parent, api_key)


if __name__ == "__main__":
    sys.exit(main())
