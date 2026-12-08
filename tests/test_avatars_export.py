"""Testes unitários e de integração da exportação e sanitização de avatars_br.json."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import avatar_cache
import ranking_renderer
import run_ranking
import security
from avatar_cache import RankingCacheDB
from ranking_renderer import SteamAvatarProvider
from security import (
    ALLOWED_STEAM_AVATAR_HOSTS,
    MAX_STEAM_AVATAR_URL_LEN,
    SAFE_AVATAR_EXT_RE,
    SAFE_AVATAR_PATH_RE,
    validate_steam_avatar_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
_STEAM_ID64_RE = re.compile(r"\A7656119[0-9]{10}\Z")
_POS_INT_STR_RE = re.compile(r"\A[1-9][0-9]*\Z")

_FASTLY_URL_1 = "https://avatars.fastly.steamstatic.com/1111111111111111111111111111111111111111_medium.jpg"
_AKAMAI_URL_2 = "https://avatars.akamai.steamstatic.com/2222222222222222222222222222222222222222_medium.jpg"
_CLOUDFLARE_URL_3 = "https://avatars.cloudflare.steamstatic.com/3333333333333333333333333333333333333333_full.png"
_DUMMY_PNG = b"\x89PNG\r\n\x1a\n"


class TestValidateSteamAvatarUrl(unittest.TestCase):
    """Valida allowlist e blocklist estritas de validate_steam_avatar_url e reexportação no renderer."""

    def test_accepts_all_official_hosts_extensions_and_valid_variants(self) -> None:
        self.assertEqual(
            ALLOWED_STEAM_AVATAR_HOSTS,
            frozenset(
                {
                    "avatars.steamstatic.com",
                    "avatars.akamai.steamstatic.com",
                    "avatars.cloudflare.steamstatic.com",
                    "avatars.fastly.steamstatic.com",
                    "steamcdn-a.akamaihd.net",
                    "cdn.akamai.steamstatic.com",
                }
            ),
        )
        for host in sorted(ALLOWED_STEAM_AVATAR_HOSTS):
            url = f"https://{host}/f3e3499461c9308bf7c836e0d3577a09361d2ae4_medium.jpg"
            with self.subTest(host=host):
                self.assertEqual(validate_steam_avatar_url(url), url)

        for ext in (".jpg", ".jpeg", ".png", ".webp", ".JPG", ".JPEG", ".PNG", ".WEBP"):
            url = f"https://avatars.steamstatic.com/abc123_medium{ext}"
            with self.subTest(ext=ext):
                self.assertEqual(validate_steam_avatar_url(url), url)

        valid_variants = [
            (
                "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/avatars/fe/fef49e7fa7e1997310d705b2a6158ff8dc1cdfeb_medium.jpg",
                "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/avatars/fe/fef49e7fa7e1997310d705b2a6158ff8dc1cdfeb_medium.jpg",
            ),
            (
                "  https://avatars.fastly.steamstatic.com/abc_medium.jpg  ",
                "https://avatars.fastly.steamstatic.com/abc_medium.jpg",
            ),
            (
                "HTTPS://AVATARS.STEAMSTATIC.COM/abc_medium.JPG",
                "HTTPS://AVATARS.STEAMSTATIC.COM/abc_medium.JPG",
            ),
            (
                "https://avatars.fastly.steamstatic.com:443/abc_medium.jpg",
                "https://avatars.fastly.steamstatic.com:443/abc_medium.jpg",
            ),
            (
                "HTTPS://AVATARS.FASTLY.STEAMSTATIC.COM:443/abc_medium.PNG",
                "HTTPS://AVATARS.FASTLY.STEAMSTATIC.COM:443/abc_medium.PNG",
            ),
            (
                "https://cdn.akamai.steamstatic.com/v1/my-avatar.v2_medium.webp",
                "https://cdn.akamai.steamstatic.com/v1/my-avatar.v2_medium.webp",
            ),
        ]
        for raw, expected in valid_variants:
            with self.subTest(raw=raw):
                self.assertEqual(validate_steam_avatar_url(raw), expected)

        prefix = "https://avatars.steamstatic.com/"
        suffix = ".jpg"
        exact_max_url = prefix + ("a" * (MAX_STEAM_AVATAR_URL_LEN - len(prefix) - len(suffix))) + suffix
        self.assertEqual(len(exact_max_url), MAX_STEAM_AVATAR_URL_LEN)
        self.assertEqual(validate_steam_avatar_url(exact_max_url), exact_max_url)

    def test_rejects_malformed_unsafe_and_bypass_inputs_without_raising(self) -> None:
        prefix = "https://avatars.steamstatic.com/"
        suffix = ".jpg"
        oversized_url = prefix + ("a" * (MAX_STEAM_AVATAR_URL_LEN - len(prefix) - len(suffix) + 1)) + suffix
        self.assertEqual(len(oversized_url), MAX_STEAM_AVATAR_URL_LEN + 1)

        invalid_inputs: list[object] = [
            # Non-str
            None,
            0,
            123,
            True,
            False,
            b"https://avatars.steamstatic.com/abc.jpg",
            [],
            {},
            # Empty / whitespace-only
            "",
            "   ",
            # Leading/trailing control or Unicode whitespace (must NOT be silently stripped)
            "\thttps://avatars.steamstatic.com/abc.jpg",
            "https://avatars.steamstatic.com/abc.jpg\t",
            "\nhttps://avatars.steamstatic.com/abc.jpg",
            "https://avatars.steamstatic.com/abc.jpg\n",
            "https://avatars.steamstatic.com/abc.jpg\r\n",
            "\u00a0https://avatars.steamstatic.com/abc.jpg",
            "https://avatars.steamstatic.com/abc.jpg\u00a0",
            # Internal whitespace / control characters
            "https://avatars.steamstatic.com/a b.jpg",
            "https://avatars.steamstatic.com/a\tb.jpg",
            "https://avatars.steamstatic.com/a\r\nb.jpg",
            "https://avatars.steamstatic.com/a\x00b.jpg",
            "https://avatars.steamstatic.com/a\x7fb.jpg",
            # Non-HTTPS / malformed schemes
            "http://avatars.steamstatic.com/abc.jpg",
            "ftp://avatars.steamstatic.com/abc.jpg",
            "javascript:alert(1)",
            "data:image/png;base64,iVBORw0KGgo=",
            "//avatars.steamstatic.com/abc.jpg",
            "https:avatars.steamstatic.com/abc.jpg",
            "https:///avatars.steamstatic.com/abc.jpg",
            # Disallowed / spoofed hosts and IP literals
            "https://evil.example/abc.jpg",
            "https://avatars.steamstatic.com.evil.example/abc.jpg",
            "https://sub.avatars.steamstatic.com/abc.jpg",
            "https://evilavatars.steamstatic.com/abc.jpg",
            "https://avatars.steamstatic.com./abc.jpg",
            "https://127.0.0.1/abc.jpg",
            "https://[::1]/abc.jpg",
            # Disallowed / malformed ports
            "https://avatars.steamstatic.com:8443/abc.jpg",
            "https://avatars.steamstatic.com:80/abc.jpg",
            "https://avatars.steamstatic.com:0443/abc.jpg",
            "https://avatars.steamstatic.com:+443/abc.jpg",
            "https://avatars.steamstatic.com:/abc.jpg",
            # Userinfo / '@' bypasses (including empty username/password)
            "https://user:pass@avatars.steamstatic.com/abc.jpg",
            "https://user@avatars.steamstatic.com/abc.jpg",
            "https://:pass@avatars.steamstatic.com/abc.jpg",
            "https://@avatars.steamstatic.com/abc.jpg",
            "https://:@avatars.steamstatic.com/abc.jpg",
            # Query, fragment, and RFC 1808 semicolon path params
            "https://avatars.steamstatic.com/abc.jpg?",
            "https://avatars.steamstatic.com/abc.jpg?x=1",
            "https://avatars.steamstatic.com/abc.jpg#",
            "https://avatars.steamstatic.com/abc.jpg#frag",
            "https://avatars.steamstatic.com/abc.jpg?#",
            "https://avatars.steamstatic.com/abc.jpg;foo=bar",
            "https://avatars.steamstatic.com/abc.jpg;",
            "https://avatars.steamstatic.com/dir;x=1/abc.jpg",
            # Path anomalies, traversal, percent-encoding, backslashes
            "https://avatars.steamstatic.com//abc.jpg",
            "https://avatars.steamstatic.com/a//b.jpg",
            "https://avatars.steamstatic.com/./abc.jpg",
            "https://avatars.steamstatic.com/../abc.jpg",
            "https://avatars.steamstatic.com/a/../b.jpg",
            "https://avatars.steamstatic.com/%2e%2e/abc.jpg",
            "https://avatars.steamstatic.com/%2E%2E/abc.jpg",
            "https://avatars.steamstatic.com/.%2e/abc.jpg",
            "https://avatars.steamstatic.com/%2e./abc.jpg",
            "https://avatars.steamstatic.com/..%2fabc.jpg",
            "https://avatars.steamstatic.com/%252e%252e/abc.jpg",
            "https://avatars.steamstatic.com/a%5cb.jpg",
            "https://avatars.steamstatic.com/a%5Cb.jpg",
            "https://avatars.steamstatic.com/a\\b.jpg",
            "https://avatars.steamstatic.com/abc%00.jpg",
            "https://avatars.steamstatic.com/a..b.jpg",
            "https://avatars.steamstatic.com/.jpg",
            "https://avatars.steamstatic.com/.hidden.jpg",
            "https://avatars.steamstatic.com/v1.0/abc.jpg",
            "https://avatars.steamstatic.com/",
            "https://avatars.steamstatic.com",
            # Disallowed / missing extensions and trailing slash
            "https://avatars.steamstatic.com/abc",
            "https://avatars.steamstatic.com/abc.svg",
            "https://avatars.steamstatic.com/abc.gif",
            "https://avatars.steamstatic.com/abc.html",
            "https://avatars.steamstatic.com/abc.php",
            "https://avatars.steamstatic.com/abc.jpg.svg",
            "https://avatars.steamstatic.com/abc.jpg/",
            # Non-ASCII / Unicode BiDi
            "https://avatars.steamstatic.com/café.jpg",
            "https://avatars.steamstatic.com/a\u00a0b.jpg",
            "https://avatars.steamstatic.com/a\u202eb.jpg",
            # Length > MAX_STEAM_AVATAR_URL_LEN (512)
            oversized_url,
        ]
        for raw in invalid_inputs:
            with self.subTest(raw=repr(raw)):
                self.assertEqual(validate_steam_avatar_url(raw), "")

    def test_ext_and_path_regex_reject_trailing_newline(self) -> None:
        self.assertIsNone(SAFE_AVATAR_EXT_RE.search("/abc.jpg\n"))
        self.assertIsNotNone(SAFE_AVATAR_EXT_RE.search("/abc.jpg"))
        self.assertIsNone(SAFE_AVATAR_PATH_RE.fullmatch("/abc.jpg\n"))
        self.assertIsNotNone(SAFE_AVATAR_PATH_RE.fullmatch("/abc.jpg"))

    def test_ranking_renderer_reexports_and_delegates_shared_validator(self) -> None:
        self.assertIs(ranking_renderer.ALLOWED_STEAM_AVATAR_HOSTS, security.ALLOWED_STEAM_AVATAR_HOSTS)
        self.assertIs(ranking_renderer.SAFE_AVATAR_EXT_RE, security.SAFE_AVATAR_EXT_RE)
        self.assertIs(ranking_renderer.validate_steam_avatar_url, security.validate_steam_avatar_url)

        provider = SteamAvatarProvider(allow_network=False)
        samples = [
            f"  {_FASTLY_URL_1}  ",
            "https://avatars.steamstatic.com/abc.jpg;foo=bar",
            "https://evil.example/abc.jpg",
            "https://@avatars.steamstatic.com/abc.jpg",
        ]
        for sample in samples:
            expected = validate_steam_avatar_url(sample)
            self.assertEqual(SteamAvatarProvider._validate_steam_avatar_url(sample), expected)
            self.assertEqual(provider._validate_steam_avatar_url(sample), expected)


class TestExportAvatarsJson(unittest.TestCase):
    """Testa RankingCacheDB.export_avatars_json, deduplicação, ordenação e proteção anti-symlink."""

    def _insert_raw_rows(self, db_path: Path, rows: list[tuple[object, ...]], *, relaxed_schema: bool = False) -> None:
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                if relaxed_schema:
                    conn.execute("DROP TABLE IF EXISTS player_avatars")
                    conn.execute(
                        """
                        CREATE TABLE player_avatars (
                            steam_id,
                            profile_id,
                            avatar_url,
                            png_blob BLOB,
                            updated_at
                        )
                        """
                    )
                conn.executemany(
                    "INSERT INTO player_avatars (steam_id, profile_id, avatar_url, png_blob, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
        finally:
            conn.close()

    def test_parse_nonneg_int_edge_cases(self) -> None:
        parse = avatar_cache._parse_nonneg_int
        self.assertEqual(parse(79327), 79327)
        self.assertEqual(parse("79327"), 79327)
        self.assertEqual(parse(" \t79327\t "), 79327)
        for bad in (0, -5, None, True, False, 79327.0, 79327.5, float("inf"), b"79327", "", "abc", "79327\n", "\u0667\u0669", "9" * 20, "9" * 5000):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(parse(bad), 0)

    def test_empty_database_exports_clean_zero_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            out = base / "avatars_br.json"
            with RankingCacheDB(base / "cache.db") as db:
                payload = db.export_avatars_json(out)

            expected = {
                "updated_at": 0,
                "source": "ranking_cache.db:player_avatars",
                "total_avatars": 0,
                "by_profile_id": {},
                "by_steam_id": {},
            }
            self.assertEqual(payload, expected)
            raw_text = out.read_text(encoding="utf-8")
            self.assertTrue(raw_text.endswith("\n"))
            self.assertFalse(raw_text.endswith("\n\n"))
            self.assertEqual(json.loads(raw_text), expected)
            self.assertEqual(list(base.glob("*.tmp")), [])

    def test_duplicate_profile_id_row_abc_exact_count_and_unsafe_url_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            db_path = base / "cache.db"
            out = base / "avatars_br.json"
            blob_marker = b"\x89PNG\r\n\x1a\nPNG_BLOB_LEAK_MARKER_SHOULD_NOT_APPEAR"

            with RankingCacheDB(db_path) as db:
                self._insert_raw_rows(
                    db_path,
                    [
                        # Row A: newest for profile_id 100
                        ("76561190000000001", 100, _FASTLY_URL_1, blob_marker, 200),
                        # Row B: older duplicate profile_id 100, valid distinct steam_id -> indexed only in by_steam_id
                        ("76561190000000002", 100, _AKAMAI_URL_2, blob_marker, 100),
                        # Row C: invalid steam_id AND shadowed duplicate profile_id 100 -> MUST NOT count!
                        ("bad-sid", 100, _CLOUDFLARE_URL_3, blob_marker, 50),
                        # Unsafe URL with huge updated_at -> MUST NOT inflate total_avatars or updated_at!
                        ("76561190000000003", 300, "https://evil.example/pwn.jpg", blob_marker, 9_999_999_999),
                        # Semicolon param URL -> rejected
                        ("76561190000000004", 400, f"{_FASTLY_URL_1};foo=bar", blob_marker, 9_999_999_998),
                    ],
                )
                payload = db.export_avatars_json(out)

            self.assertEqual(payload["total_avatars"], 2)
            self.assertEqual(payload["updated_at"], 200)
            self.assertEqual(payload["by_profile_id"], {"100": _FASTLY_URL_1})
            self.assertEqual(
                payload["by_steam_id"],
                {
                    "76561190000000001": _FASTLY_URL_1,
                    "76561190000000002": _AKAMAI_URL_2,
                },
            )
            raw_text = out.read_text(encoding="utf-8")
            self.assertNotIn("PNG_BLOB_LEAK_MARKER_SHOULD_NOT_APPEAR", raw_text)
            self.assertNotIn("png_blob", raw_text)

    def test_sanitizes_malformed_ids_and_timestamps_with_deterministic_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            db_path = base / "cache.db"
            out_str = str(base / "nested" / "sub" / "avatars_br.json")

            with RankingCacheDB(db_path) as db:
                self._insert_raw_rows(
                    db_path,
                    [
                        # profile_id=0 with valid steam_id -> by_steam_id only
                        ("76561190000000010", 0, _FASTLY_URL_1, _DUMMY_PNG, 500),
                        # invalid steam_id variants (newline, spaces, Arabic-Indic digits) with valid profile_ids
                        ("76561197963172584\n", 9, _FASTLY_URL_1, _DUMMY_PNG, 400),
                        (" 76561197963172584 ", "79327", _AKAMAI_URL_2, _DUMMY_PNG, 410),
                        ("7656119\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669", 100, _CLOUDFLARE_URL_3, _DUMMY_PNG, 420),
                        # malformed profile_ids with valid steam_ids -> by_steam_id only
                        ("76561190000000021", -5, _FASTLY_URL_1, _DUMMY_PNG, 100),
                        ("76561190000000022", None, _FASTLY_URL_1, _DUMMY_PNG, 100),
                        ("76561190000000023", 79327.5, _FASTLY_URL_1, _DUMMY_PNG, 100),
                        ("76561190000000024", "abc", _FASTLY_URL_1, _DUMMY_PNG, 100),
                        ("76561190000000025", "\u0667\u0669", _FASTLY_URL_1, _DUMMY_PNG, 100),
                        ("76561190000000026", "9" * 5000, _FASTLY_URL_1, _DUMMY_PNG, 100),
                        # both IDs invalid -> skipped completely
                        ("bad-id", 0, _FASTLY_URL_1, _DUMMY_PNG, 9999),
                        # non-string avatar_url -> skipped completely
                        ("76561190000000099", 999, b"https://avatars.steamstatic.com/raw.jpg", _DUMMY_PNG, 9999),
                        # corrupted TEXT updated_at vs valid integer on duplicate profile_id 555 -> integer (200) MUST win!
                        ("bad-text-ts", 555, _CLOUDFLARE_URL_3, _DUMMY_PNG, "oops"),
                        ("bad-int-ts", 555, _FASTLY_URL_1, _DUMMY_PNG, 200),
                        # two rows clamped to ts=0 ("oops" vs -100) on duplicate profile_id 777 -> steam_id ASC ("a_bad") MUST win!
                        ("b_bad", 777, _CLOUDFLARE_URL_3, _DUMMY_PNG, "oops"),
                        ("a_bad", 777, _AKAMAI_URL_2, _DUMMY_PNG, -100),
                        # equal positive timestamp tie-break -> steam_id ASC wins on duplicate profile_id 888
                        ("z_tie", 888, _CLOUDFLARE_URL_3, _DUMMY_PNG, 300),
                        ("a_tie", 888, _FASTLY_URL_1, _DUMMY_PNG, 300),
                        # NULL updated_at clamped to 0
                        ("null_ts", 1000, _FASTLY_URL_1, _DUMMY_PNG, None),
                    ],
                    relaxed_schema=True,
                )
                payload = db.export_avatars_json(out_str)

            out_path = Path(out_str)
            self.assertTrue(out_path.is_file())
            self.assertEqual(list(payload.keys()), ["updated_at", "source", "total_avatars", "by_profile_id", "by_steam_id"])
            self.assertEqual(payload["updated_at"], 500)

            # Numeric sort for by_profile_id ("9" before "100" before "1000" before "79327")
            self.assertEqual(
                list(payload["by_profile_id"].keys()),
                ["9", "100", "555", "777", "888", "1000", "79327"],
            )
            self.assertEqual(payload["by_profile_id"]["555"], _FASTLY_URL_1)
            self.assertEqual(payload["by_profile_id"]["777"], _AKAMAI_URL_2)
            self.assertEqual(payload["by_profile_id"]["888"], _FASTLY_URL_1)
            self.assertEqual(payload["by_profile_id"]["79327"], _AKAMAI_URL_2)

            # Lexicographic sort for by_steam_id (no invalid steam_ids)
            expected_sids = [
                "76561190000000010",
                "76561190000000021",
                "76561190000000022",
                "76561190000000023",
                "76561190000000024",
                "76561190000000025",
                "76561190000000026",
            ]
            self.assertEqual(list(payload["by_steam_id"].keys()), expected_sids)
            # 7 steam-only rows + 7 profile-only rows = 14 distinct indexed rows
            self.assertEqual(payload["total_avatars"], 14)

            raw_text = out_path.read_text(encoding="utf-8")
            self.assertTrue(raw_text.endswith("\n"))
            self.assertEqual(list(out_path.parent.glob("*.tmp")), [])

    def test_rejects_live_and_dangling_symlink_targets_without_tmp_residuals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            real_target = base / "victim.json"
            real_target.write_text('{"keep": true}\n', encoding="utf-8")

            live_link = base / "live_avatars.json"
            live_link.symlink_to(real_target)

            dangling_link = base / "dangling_avatars.json"
            dangling_link.symlink_to(base / "does_not_exist.json")

            with RankingCacheDB(base / "cache.db") as db:
                db.save_cached_avatar("76561197963172584", _FASTLY_URL_1, _DUMMY_PNG, profile_id=79327)
                with self.assertRaises(RuntimeError):
                    db.export_avatars_json(live_link)
                with self.assertRaises(RuntimeError):
                    db.export_avatars_json(dangling_link)

            self.assertEqual(real_target.read_text(encoding="utf-8"), '{"keep": true}\n')
            self.assertFalse((base / "does_not_exist.json").exists())
            self.assertEqual([p.name for p in base.iterdir() if p.name.endswith(".tmp")], [])


class TestCommittedAvatarsAndWorkflow(unittest.TestCase):
    """Valida integridade do snapshot avatars_br.json versionado e configuração do workflow."""

    def test_committed_avatars_br_json_integrity(self) -> None:
        avatars_path = REPO_ROOT / "avatars_br.json"
        self.assertTrue(avatars_path.is_file(), "avatars_br.json deve existir na raiz do repositório.")
        self.assertFalse(avatars_path.is_symlink())

        raw_text = avatars_path.read_text(encoding="utf-8")
        self.assertTrue(raw_text.endswith("\n"))
        self.assertFalse(raw_text.endswith("\n\n"))
        self.assertNotIn("png_blob", raw_text)
        self.assertNotIn("iVBORw0KGgo", raw_text)

        payload = json.loads(raw_text)
        self.assertIsInstance(payload, dict)
        self.assertEqual(
            list(payload.keys()),
            ["updated_at", "source", "total_avatars", "by_profile_id", "by_steam_id"],
        )
        self.assertEqual(payload["source"], "ranking_cache.db:player_avatars")
        self.assertIsInstance(payload["updated_at"], int)
        self.assertNotIsInstance(payload["updated_at"], bool)
        self.assertGreater(payload["updated_at"], 0)

        self.assertIsInstance(payload["total_avatars"], int)
        self.assertNotIsInstance(payload["total_avatars"], bool)
        self.assertGreater(payload["total_avatars"], 0)

        by_pid = payload["by_profile_id"]
        by_sid = payload["by_steam_id"]
        self.assertIsInstance(by_pid, dict)
        self.assertIsInstance(by_sid, dict)
        self.assertGreaterEqual(payload["total_avatars"], max(len(by_pid), len(by_sid)))
        self.assertLessEqual(payload["total_avatars"], len(by_pid) + len(by_sid))

        pid_keys = list(by_pid.keys())
        self.assertEqual(pid_keys, sorted(pid_keys, key=int))
        for k, url in by_pid.items():
            self.assertRegex(k, _POS_INT_STR_RE)
            self.assertEqual(validate_steam_avatar_url(url), url)

        sid_keys = list(by_sid.keys())
        self.assertEqual(sid_keys, sorted(sid_keys))
        for k, url in by_sid.items():
            self.assertRegex(k, _STEAM_ID64_RE)
            self.assertEqual(validate_steam_avatar_url(url), url)

        self.assertEqual(raw_text, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def test_ranking_workflow_scans_and_stages_avatars_br_json(self) -> None:
        wf = (REPO_ROOT / ".github" / "workflows" / "ranking_unificado.yml").read_text(encoding="utf-8")
        grep_match = re.search(r'if grep -RInE "\$\{SECRET_PATTERN\}" \\\n([^\n]+)', wf)
        self.assertIsNotNone(grep_match)
        self.assertIn("avatars_br.json", grep_match.group(1).split())

        add_match = re.search(r"for f in ([^;]+); do", wf)
        self.assertIsNotNone(add_match)
        self.assertIn("avatars_br.json", add_match.group(1).split())


class _FakeDiscordClient:
    """Stub determinístico de DiscordRankingClient sem chamadas de rede."""

    configured: bool = False
    panel1_msg_id: str = "msg-panel-1"
    save_on_publish: tuple[str, str, int] | None = None

    def __init__(self, webhook_url: str = "", bot_username: str = "", db=None, catalog_json_path=None) -> None:
        self.webhook_url = webhook_url
        self.bot_username = bot_username
        self.db = db
        self.catalog_json_path = catalog_json_path

    @property
    def is_configured(self) -> bool:
        return self.configured

    def get_avatar_provider(self, allow_network: bool = True):
        return object()

    def upsert_ranking_panel(self, **kwargs) -> str:
        if self.save_on_publish and self.db is not None:
            sid, url, pid = self.save_on_publish
            self.db.save_cached_avatar(sid, url, _DUMMY_PNG, profile_id=pid)
        return self.panel1_msg_id

    def upsert_arranged_teams_panel(self, **kwargs) -> str:
        return "msg-panel-2"

    def cleanup_pending_deletes(self, **kwargs) -> None:
        return None


def _run_sync_isolated(
    base: Path,
    *,
    dry_run: bool = False,
    discord_configured: bool = False,
    panel1_msg_id: str = "msg-panel-1",
    save_on_publish: tuple[str, str, int] | None = None,
    respect_daily_schedule: bool = False,
    extra_patches: list | None = None,
) -> tuple[int, int]:
    """Executa run_ranking_sync com RankingCacheDB real em `base` e rede/render/Discord mockados."""
    cfg_path = base / "config.json"
    render_calls = 0

    def _fake_render(**kwargs):
        nonlocal render_calls
        render_calls += 1
        return []

    class _ConfiguredFake(_FakeDiscordClient):
        configured = discord_configured

    _ConfiguredFake.panel1_msg_id = panel1_msg_id
    _ConfiguredFake.save_on_publish = save_on_publish

    minimal_cfg = {
        "cache_db_path": "./ranking_cache.db",
        "custom_players": [],
        "discord_webhook_url": "",
        "bot_username": "Test Bot",
    }
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.dict(os.environ, {"SQLITE_DB_PATH": "", "DISCORD_RANKING_WEBHOOK_URL": ""}, clear=False)
        )
        stack.enter_context(patch.object(run_ranking, "refresh_core_br_roster", return_value=None))
        stack.enter_context(patch.object(run_ranking, "load_config", return_value=minimal_cfg))
        stack.enter_context(patch.object(run_ranking, "save_config", return_value=None))
        stack.enter_context(patch.object(run_ranking, "RelicRankingClient", return_value=object()))
        stack.enter_context(patch.object(run_ranking, "merge_catalog_with_custom_players", return_value=[]))
        stack.enter_context(patch.object(run_ranking, "export_players_files", return_value=None))
        stack.enter_context(patch.object(run_ranking, "Coh3StatsOpenDataClient", return_value=object()))
        stack.enter_context(patch.object(run_ranking, "sync_brazilian_2v2_arranged_matches", return_value=None))
        stack.enter_context(patch.object(run_ranking, "sync_recent_brazilian_2v2_matches_from_relic", return_value=None))
        stack.enter_context(patch.object(run_ranking, "export_arranged_teams_files", return_value=None))
        stack.enter_context(patch.object(run_ranking, "sync_bg_automatch_combat_stats", return_value=None))
        stack.enter_context(patch.object(run_ranking, "export_unified_skill_ranking", return_value=[]))
        stack.enter_context(patch.object(run_ranking, "_render_all_panel_attachments", side_effect=_fake_render))
        stack.enter_context(patch.object(run_ranking, "DiscordRankingClient", _ConfiguredFake))
        for p in extra_patches or []:
            stack.enter_context(p)
        rc = run_ranking.run_ranking_sync(
            config_path=cfg_path,
            dry_run=dry_run,
            skip_battlegroups=True,
            respect_daily_schedule=respect_daily_schedule,
        )
    return rc, render_calls


class TestRunRankingAvatarsIntegration(unittest.TestCase):
    """Valida todos os caminhos de saída de run_ranking_sync com exportação de avatars_br.json."""

    def _seed_db(self, base: Path) -> None:
        with RankingCacheDB(base / "ranking_cache.db") as db:
            db.save_cached_avatar("76561197963172584", _FASTLY_URL_1, _DUMMY_PNG, profile_id=79327)

    def test_exports_avatars_on_dry_run_early_return(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self._seed_db(base)
            rc, render_calls = _run_sync_isolated(base, dry_run=True, discord_configured=False)
            self.assertEqual(rc, 0)
            self.assertEqual(render_calls, 0)
            payload = json.loads((base / "avatars_br.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["total_avatars"], 1)
            self.assertEqual(payload["by_profile_id"]["79327"], _FASTLY_URL_1)

    def test_exports_avatars_on_unconfigured_webhook_early_return(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self._seed_db(base)
            rc, render_calls = _run_sync_isolated(base, dry_run=False, discord_configured=False)
            self.assertEqual(rc, 0)
            self.assertEqual(render_calls, 1)
            payload = json.loads((base / "avatars_br.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["total_avatars"], 1)
            self.assertEqual(payload["by_steam_id"]["76561197963172584"], _FASTLY_URL_1)

    def test_exports_avatars_after_normal_publish_including_new_avatar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self._seed_db(base)
            rc, _ = _run_sync_isolated(
                base,
                dry_run=False,
                discord_configured=True,
                panel1_msg_id="msg-1",
                save_on_publish=("76561198000000002", _AKAMAI_URL_2, 88888),
            )
            self.assertEqual(rc, 0)
            payload = json.loads((base / "avatars_br.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["total_avatars"], 2)
            self.assertEqual(payload["by_profile_id"]["79327"], _FASTLY_URL_1)
            self.assertEqual(payload["by_profile_id"]["88888"], _AKAMAI_URL_2)

    def test_exports_avatars_and_preserves_exit_code_1_on_panel1_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self._seed_db(base)
            rc, _ = _run_sync_isolated(
                base,
                dry_run=False,
                discord_configured=True,
                panel1_msg_id="",
                save_on_publish=("76561198000000002", _AKAMAI_URL_2, 88888),
            )
            self.assertEqual(rc, 1)
            payload = json.loads((base / "avatars_br.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["total_avatars"], 2)

    def test_export_failure_warns_without_failing_or_masking_original_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self._seed_db(base)
            with self.assertLogs("coh3_ranking.main", level="WARNING") as cm:
                rc, _ = _run_sync_isolated(
                    base,
                    dry_run=True,
                    extra_patches=[
                        patch.object(RankingCacheDB, "export_avatars_json", side_effect=OSError("disk full"))
                    ],
                )
            self.assertEqual(rc, 0)
            self.assertTrue(any("avatars_br.json" in msg for msg in cm.output))

            with self.assertLogs("coh3_ranking.main", level="WARNING"):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    _run_sync_isolated(
                        base,
                        dry_run=False,
                        discord_configured=True,
                        extra_patches=[
                            patch.object(run_ranking, "export_unified_skill_ranking", side_effect=RuntimeError("boom")),
                            patch.object(RankingCacheDB, "export_avatars_json", side_effect=OSError("disk full")),
                        ],
                    )

    def test_schedule_guard_not_due_leaves_avatars_br_json_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self._seed_db(base)
            sentinel = '{"sentinel": true}\n'
            avatars_path = base / "avatars_br.json"
            avatars_path.write_text(sentinel, encoding="utf-8")

            rc, render_calls = _run_sync_isolated(
                base,
                dry_run=False,
                discord_configured=True,
                respect_daily_schedule=True,
                extra_patches=[
                    patch.object(
                        run_ranking,
                        "evaluate_ranking_schedule",
                        return_value={"due": False, "reason": "slot já publicado"},
                    )
                ],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(render_calls, 0)
            self.assertEqual(avatars_path.read_text(encoding="utf-8"), sentinel)


if __name__ == "__main__":
    unittest.main()
