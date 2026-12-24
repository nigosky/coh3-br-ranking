#!/usr/bin/env python3
"""Health-check diário dos JSONs públicos e endpoints do portal Discord Veteranos CoH3 Brasil."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from security import (
    configure_secure_logging,
    get_thread_no_redirect_https_opener,
    read_bounded_http_body,
    redact_secrets,
    validate_discord_webhook_url,
    validate_https_endpoint,
)

configure_secure_logging(level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("coh3_ranking.health_check")

RAW_BASE = "https://raw.githubusercontent.com/nigosky/coh3-br-ranking/main"
SITE_URL = "https://discordveteranos.com.br/"
ALLOWED_CHECK_HOSTS: frozenset[str] = frozenset({"raw.githubusercontent.com", "discordveteranos.com.br"})
RAW_PATH_RE = re.compile(r"^/nigosky/coh3-br-ranking/main/[a-zA-Z0-9_.-]+\.json$")
MAX_CHECK_BYTES = 6 * 1024 * 1024

EXPECTED_JSON_CHECKS: tuple[tuple[str, float, str], ...] = (
    ("ranking_unificado_br.json", 36.0, "updated_at"),
    ("community_sp_deltas_br.json", 36.0, "updated_at"),
    ("radar_relic_stats.json", 36.0, "updated_at"),
    ("times_arranjados_2v2_br.json", 36.0, "updated_at"),
    ("times_arranjados_3v3_br.json", 36.0, "updated_at"),
    ("times_arranjados_4v4_br.json", 36.0, "updated_at"),
    ("corrida_anual_br_2027.json", 36.0, "updated_at"),
    ("campeoes_battlegroups_br.json", 36.0, "generated_at"),
    ("boletim_diario_br.json", 36.0, "generated_at"),
    ("ranking_comebacks_br.json", 36.0, "updated_at"),
    ("vac_bans_br.json", 48.0, "updated_at"),
    ("history_30d_br.json", 36.0, "updated_at"),
)


def _parse_ts(raw: Any) -> int:
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    text = str(raw or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def evaluate_json_health(
    name: str,
    payload: Any,
    *,
    ts_field: str,
    max_age_hours: float,
    now_ts: int,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"name": name, "ok": False, "age_hours": None, "reason": "JSON raiz inválido"}
    ts = _parse_ts(payload.get(ts_field))
    if ts <= 0:
        return {"name": name, "ok": False, "age_hours": None, "reason": f"Campo '{ts_field}' ausente"}
    age_h = round(max(0.0, (int(now_ts) - ts) / 3600.0), 1)
    if age_h > float(max_age_hours):
        return {"name": name, "ok": False, "age_hours": age_h, "reason": f"Desatualizado ({age_h}h > {max_age_hours}h)"}
    return {"name": name, "ok": True, "age_hours": age_h, "reason": "ok"}


def _fetch_bytes(url: str, *, path_prefix: str = "", path_regex: re.Pattern[str] | None = None, headers: dict[str, str] | None = None) -> bytes:
    validate_https_endpoint(url, ALLOWED_CHECK_HOSTS, path_prefix=path_prefix, path_regex=path_regex)
    opener = get_thread_no_redirect_https_opener()
    req_headers = {"User-Agent": "CoH3-Brasil-HealthCheck/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with opener.open(req, timeout=20) as resp:
        return read_bounded_http_body(resp, MAX_CHECK_BYTES)


def _send_discord_alert(webhook_url: str, failures: list[dict[str, Any]]) -> bool:
    if not webhook_url or not validate_discord_webhook_url(webhook_url):
        return False
    lines = ["⚠️ **CoH3 Brasil — Alerta de Health-Check**"]
    for f in failures[:12]:
        lines.append(f"- `{f['name']}`: {f['reason']}")
    body = json.dumps(
        {
            "username": "CoH3 Brasil • Monitor",
            "content": "\n".join(lines)[:1900],
            "allowed_mentions": {"parse": []},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "CoH3-Brasil-HealthCheck/1.0"},
        method="POST",
    )
    opener = get_thread_no_redirect_https_opener()
    with opener.open(req, timeout=15) as resp:
        return 200 <= int(getattr(resp, "status", 200)) < 300


def run_health_check(*, now_ts: int | None = None, send_alert: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ref_ts = int(now_ts if now_ts is not None else time.time())
    results: list[dict[str, Any]] = []

    for filename, max_age_h, ts_field in EXPECTED_JSON_CHECKS:
        url = f"{RAW_BASE}/{filename}"
        try:
            raw = _fetch_bytes(url, path_prefix="/nigosky/coh3-br-ranking/main/", path_regex=RAW_PATH_RE)
            parsed = json.loads(raw.decode("utf-8-sig"))
            results.append(evaluate_json_health(filename, parsed, ts_field=ts_field, max_age_hours=max_age_h, now_ts=ref_ts))
        except Exception as exc:
            results.append({"name": filename, "ok": False, "age_hours": None, "reason": redact_secrets(exc)[:140]})

    # Site principal
    try:
        html = _fetch_bytes(SITE_URL, path_prefix="/")
        ok_html = b"/assets/index-" in html
        results.append({"name": "discordveteranos.com.br/", "ok": ok_html, "age_hours": 0.0, "reason": "ok" if ok_html else "Bundle ausente no HTML"})
    except Exception as exc:
        results.append({"name": "discordveteranos.com.br/", "ok": False, "age_hours": None, "reason": redact_secrets(exc)[:140]})

    # Proxy Corrida BR 1v1
    try:
        raw_api = _fetch_bytes(
            "https://discordveteranos.com.br/api/br-race-preview",
            path_prefix="/api/",
            headers={"Accept": "application/json", "X-Requested-With": "CoH3BR-Portal"},
        )
        api_doc = json.loads(raw_api.decode("utf-8-sig"))
        matches_cnt = len(api_doc.get("matches") or []) if isinstance(api_doc, dict) else 0
        ok_api = matches_cnt > 0
        results.append({"name": "/api/br-race-preview", "ok": ok_api, "age_hours": 0.0, "reason": f"ok ({matches_cnt} jogos)" if ok_api else "0 partidas"})
    except Exception as exc:
        results.append({"name": "/api/br-race-preview", "ok": False, "age_hours": None, "reason": redact_secrets(exc)[:140]})

    failures = [r for r in results if not r["ok"]]
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        lines = ["### 🩺 CoH3 Brasil — Health-Check Diário", "", "| Recurso | Status | Idade | Detalhe |", "|---|---|---|---|"]
        for r in results:
            status_txt = "✅ OK" if r["ok"] else "❌ ALERTA"
            age_txt = f"{r['age_hours']}h" if r["age_hours"] is not None else "—"
            lines.append(f"| `{r['name']}` | {status_txt} | {age_txt} | {r['reason']} |")
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    if failures and send_alert:
        wh = os.environ.get("DISCORD_RANKING_WEBHOOK_URL", "").strip()
        if wh:
            try:
                _send_discord_alert(wh, failures)
            except Exception as exc:
                logger.warning("Falha ao enviar alerta Discord: %s", redact_secrets(exc))

    for r in results:
        level = logging.INFO if r["ok"] else logging.ERROR
        logger.log(level, "%s %s (%s)", "OK" if r["ok"] else "FAIL", r["name"], r["reason"])

    return results, failures


def main() -> int:
    _, failures = run_health_check()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
