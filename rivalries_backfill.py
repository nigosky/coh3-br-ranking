#!/usr/bin/env python3
"""Backfill retroativo (2023–presente) de Rivalidades & Mapas via COH3 Stats Open Data.

Lê os dumps diários públicos `storage.coh3stats.com/matches/matches-{day_ts}.json`
de forma incremental e retomável (`rivalries_backfill_state.json`), consolidando
para cada jogador brasileiro catalogado (sem smurfs):
  - Maiores Carrascos (adversários para quem mais perde, BR ou internacional)
  - Maiores Fregueses (adversários contra quem mais vence)
  - Melhor mapa e mapa mais difícil (Criptonita)
  - Total de partidas históricas analisadas e intervalo de datas

Gera `historico_rivalidades_br.json` em formato compacto para consumo direto no portal.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from anti_carry import KNOWN_SMURF_PIDS
from arranged_teams import Coh3StatsOpenDataClient
from comebacks import _fetch_remote_br_community
from roster import CORE_BR_ROSTER, MANUAL_OTHER_BR_ALIASES, is_excluded_suspected_foreign_pid
from security import atomic_write_text, configure_secure_logging, strip_unsafe_chars

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.rivalries_backfill")

STATE_FILENAME = "rivalries_backfill_state.json"
OUTPUT_FILENAME = "historico_rivalidades_br.json"
COH3_LAUNCH_UTC = int(datetime(2023, 2, 23, 0, 0, 0, tzinfo=timezone.utc).timestamp())
AUTOMATCH_TYPES: frozenset[int] = frozenset({1, 2, 3, 4, 20, 21, 22, 23})
DAY_SEC = 86400
MAX_CONSECUTIVE_404 = 21


def _utc_midnight(ts: int) -> int:
    return (int(ts) // DAY_SEC) * DAY_SEC


def _load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _load_br_profile_ids(base_dir: Path) -> tuple[set[int], dict[int, str]]:
    br_pids: set[int] = set()
    aliases: dict[int, str] = {}

    for row in CORE_BR_ROSTER:
        pid = int(row.get("profile_id") or 0)
        if pid <= 0 or pid in KNOWN_SMURF_PIDS:
            continue
        br_pids.add(pid)
        aliases[pid] = strip_unsafe_chars(str(row.get("alias") or f"#{pid}"))

    for row in MANUAL_OTHER_BR_ALIASES:
        pid = int(row.get("profile_id") or 0)
        if pid <= 0 or pid in KNOWN_SMURF_PIDS or is_excluded_suspected_foreign_pid(pid):
            continue
        br_pids.add(pid)
        aliases.setdefault(pid, strip_unsafe_chars(str(row.get("alias") or f"#{pid}")))

    uni = _load_json(base_dir / "ranking_unificado_br.json", {})
    for row in uni.get("rankings", []):
        pid = int(row.get("profile_id") or 0)
        if pid <= 0 or pid in KNOWN_SMURF_PIDS or is_excluded_suspected_foreign_pid(pid):
            continue
        br_pids.add(pid)
        alias = strip_unsafe_chars(str(row.get("alias") or ""))
        if alias:
            aliases[pid] = alias

    try:
        comm_doc = _fetch_remote_br_community()
        raw_groups = []
        if isinstance(comm_doc, dict):
            for key in ("players", "dormant_players"):
                grp = comm_doc.get(key)
                if isinstance(grp, list):
                    raw_groups.extend(grp)
                elif isinstance(grp, dict):
                    raw_groups.extend(grp.values())
        elif isinstance(comm_doc, list):
            raw_groups.extend(comm_doc)
        for entry in raw_groups:
            if not isinstance(entry, dict):
                continue
            pid = int(entry.get("profile_id") or 0)
            if pid <= 0 or pid in KNOWN_SMURF_PIDS or is_excluded_suspected_foreign_pid(pid):
                continue
            br_pids.add(pid)
            alias = strip_unsafe_chars(str(entry.get("alias") or entry.get("current_alias") or ""))
            if alias and pid not in aliases:
                aliases[pid] = alias
    except Exception as exc:
        logger.warning("Não foi possível carregar br_community remoto: %s", exc)

    return br_pids, aliases


def _clean_map_name(raw: Any) -> str:
    s = strip_unsafe_chars(str(raw or "")).strip()
    if not s:
        return ""
    for suffix in ("_2p", "_4p", "_6p", "_8p", "_1v1", "_2v2", "_3v3", "_4v4"):
        if s.lower().endswith(suffix):
            s = s[: -len(suffix)]
            break
    return s.replace("_", " ").strip().title()


def _extract_match_sides(match: dict[str, Any]) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    winners: list[tuple[int, str]] = []
    losers: list[tuple[int, str]] = []
    reports = match.get("matchhistoryreportresults") or []
    if not isinstance(reports, list):
        return winners, losers

    # Mapa auxiliar de nomes em matchhistorymember / profiles se disponível
    alias_by_pid: dict[int, str] = {}
    for prof in match.get("profiles") or []:
        if isinstance(prof, dict):
            pid = int(prof.get("profile_id") or 0)
            al = strip_unsafe_chars(str(prof.get("alias") or ""))
            if pid > 0 and al:
                alias_by_pid[pid] = al

    for rep in reports:
        if not isinstance(rep, dict):
            continue
        pid = int(rep.get("profile_id") or 0)
        if pid <= 0:
            continue
        result = int(rep.get("resulttype") or 0)
        al = strip_unsafe_chars(str(rep.get("alias") or alias_by_pid.get(pid) or f"#{pid}"))
        if result == 1:
            winners.append((pid, al))
        elif result == 0:
            losers.append((pid, al))

    return winners, losers


def build_compact_output(
    state: dict[str, Any],
    br_pids: set[int],
    br_aliases: dict[int, str],
) -> dict[str, Any]:
    players_raw: dict[str, Any] = state.get("players") or {}
    opp_names: dict[str, str] = state.get("opp_names") or {}
    out_players: dict[str, Any] = {}

    for pid_str, rec in players_raw.items():
        pid = int(pid_str)
        if pid not in br_pids:
            continue
        total_games = int(rec.get("g") or 0)
        if total_games <= 0:
            continue

        carrascos = []
        fregueses = []
        for opid_str, wl in (rec.get("opp") or {}).items():
            w, l = int(wl[0]), int(wl[1])
            tot = w + l
            if tot < 2:
                continue
            opid = int(opid_str)
            alias = br_aliases.get(opid) or opp_names.get(opid_str) or f"#{opid}"
            wr = round((w * 100) / tot)
            item = {"pid": opid, "alias": alias, "w": w, "l": l, "wr": wr, "br": opid in br_pids}
            if l > w:
                carrascos.append(item)
            elif w > l:
                fregueses.append(item)

        carrascos.sort(key=lambda x: (-x["l"], x["wr"], -x["w"]))
        fregueses.sort(key=lambda x: (-x["w"], -x["wr"], x["l"]))

        best_map = None
        worst_map = None
        for mname, wl in (rec.get("map") or {}).items():
            w, l = int(wl[0]), int(wl[1])
            tot = w + l
            if tot < 3:
                continue
            wr = round((w * 100) / tot)
            item = {"map": mname, "w": w, "l": l, "wr": wr}
            if best_map is None or wr > best_map["wr"] or (wr == best_map["wr"] and tot > best_map["w"] + best_map["l"]):
                best_map = item
            if worst_map is None or wr < worst_map["wr"] or (wr == worst_map["wr"] and tot > worst_map["w"] + worst_map["l"]):
                worst_map = item

        if best_map and worst_map and best_map["map"] == worst_map["map"]:
            if best_map["wr"] >= 50:
                worst_map = None
            else:
                best_map = None

        out_players[pid_str] = {
            "games": total_games,
            "carrascos": carrascos[:5],
            "fregueses": fregueses[:5],
            "best_map": best_map,
            "worst_map": worst_map,
        }

    days_done = sorted(int(d) for d in (state.get("scanned_days") or []))
    since_iso = (
        datetime.fromtimestamp(days_done[0], tz=timezone.utc).strftime("%Y-%m-%d")
        if days_done
        else None
    )
    until_iso = (
        datetime.fromtimestamp(days_done[-1], tz=timezone.utc).strftime("%Y-%m-%d")
        if days_done
        else None
    )

    return {
        "schema_version": 1,
        "updated_at": int(time.time()),
        "source": "COH3 Stats Open Data (storage.coh3stats.com)",
        "days_scanned": len(days_done),
        "since_date": since_iso,
        "until_date": until_iso,
        "backfill_complete": bool(state.get("backfill_complete")),
        "total_players": len(out_players),
        "by_profile_id": out_players,
    }


def run_backfill(base_dir: Path, max_seconds: float, max_days_per_run: int) -> None:
    started = time.monotonic()
    br_pids, br_aliases = _load_br_profile_ids(base_dir)
    logger.info("Comunidade BR carregada: %d contas principais.", len(br_pids))

    state_path = base_dir / STATE_FILENAME
    state = _load_json(
        state_path,
        {
            "scanned_days": [],
            "backfill_complete": False,
            "opp_names": {},
            "players": {},
        },
    )
    scanned_set: set[int] = {int(d) for d in state.get("scanned_days", [])}
    opp_names: dict[str, str] = state.setdefault("opp_names", {})
    players_state: dict[str, Any] = state.setdefault("players", {})

    today_mid = _utc_midnight(int(time.time())) - DAY_SEC
    # Fila de dias pendentes: do mais recente (ontem) voltando até o lançamento do CoH3 (2023-02-23)
    pending_days = [
        d for d in range(today_mid, COH3_LAUNCH_UTC - 1, -DAY_SEC) if d not in scanned_set
    ]
    logger.info(
        "Dias já processados: %d | Dias pendentes até 2023-02-23: %d",
        len(scanned_set),
        len(pending_days),
    )

    client = Coh3StatsOpenDataClient(min_interval_sec=0.12, timeout_sec=35.0)
    processed_now = 0
    consecutive_404 = 0

    for day_ts in pending_days:
        if processed_now >= max_days_per_run:
            break
        if time.monotonic() - started >= max_seconds:
            logger.info("Tempo limite (%.0fs) atingido; salvando progresso retomável.", max_seconds)
            break

        matches = client.fetch_day_matches(day_ts=day_ts, retries=2)
        if matches is None:
            consecutive_404 += 1
            if consecutive_404 >= MAX_CONSECUTIVE_404 and day_ts < today_mid - 30 * DAY_SEC:
                logger.info("Fim do arquivo histórico detectado em %d (%d 404 seguidos).", day_ts, consecutive_404)
                state["backfill_complete"] = True
                break
            continue

        consecutive_404 = 0
        day_br_matches = 0

        for m in matches:
            if not isinstance(m, dict):
                continue
            mtype = int(m.get("matchtype_id") or 0)
            if mtype not in AUTOMATCH_TYPES:
                continue

            winners, losers = _extract_match_sides(m)
            if not winners or not losers:
                continue

            br_in_win = [p for p in winners if p[0] in br_pids]
            br_in_loss = [p for p in losers if p[0] in br_pids]
            if not br_in_win and not br_in_loss:
                continue

            day_br_matches += 1
            map_name = _clean_map_name(m.get("mapname"))

            for pid, _ in br_in_win:
                p_rec = players_state.setdefault(str(pid), {"g": 0, "opp": {}, "map": {}})
                p_rec["g"] += 1
                if map_name:
                    mw = p_rec["map"].setdefault(map_name, [0, 0])
                    mw[0] += 1
                for opid, oalias in losers:
                    if opid == pid:
                        continue
                    ow = p_rec["opp"].setdefault(str(opid), [0, 0])
                    ow[0] += 1
                    if oalias and str(opid) not in opp_names:
                        opp_names[str(opid)] = oalias

            for pid, _ in br_in_loss:
                p_rec = players_state.setdefault(str(pid), {"g": 0, "opp": {}, "map": {}})
                p_rec["g"] += 1
                if map_name:
                    mw = p_rec["map"].setdefault(map_name, [0, 0])
                    mw[1] += 1
                for opid, oalias in winners:
                    if opid == pid:
                        continue
                    ow = p_rec["opp"].setdefault(str(opid), [0, 0])
                    ow[1] += 1
                    if oalias and str(opid) not in opp_names:
                        opp_names[str(opid)] = oalias

        scanned_set.add(day_ts)
        processed_now += 1
        if processed_now % 10 == 0:
            day_str = datetime.fromtimestamp(day_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            logger.info("Processados +%d dias (atual: %s, %d jogos BR no dia).", processed_now, day_str, day_br_matches)

    state["scanned_days"] = sorted(scanned_set)
    if not [d for d in range(today_mid, COH3_LAUNCH_UTC - 1, -DAY_SEC) if d not in scanned_set]:
        state["backfill_complete"] = True

    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, separators=(",", ":")))
    compact = build_compact_output(state, br_pids, br_aliases)
    out_path = base_dir / OUTPUT_FILENAME
    atomic_write_text(out_path, json.dumps(compact, ensure_ascii=False, separators=(",", ":")))
    logger.info(
        "Concluído: +%d dias nesta execução (%d total, %s..%s), %d jogadores BR salvos em %s.",
        processed_now,
        compact["days_scanned"],
        compact["since_date"],
        compact["until_date"],
        compact["total_players"],
        OUTPUT_FILENAME,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill retroativo de rivalidades BR (COH3 Stats Open Data)")
    parser.add_argument("--max-seconds", type=float, default=360.0)
    parser.add_argument("--max-days", type=int, default=180)
    args = parser.parse_args()
    run_backfill(Path(__file__).resolve().parent, max_seconds=args.max_seconds, max_days_per_run=args.max_days)


if __name__ == "__main__":
    main()
