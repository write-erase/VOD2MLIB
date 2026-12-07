"""v2.1.1: scheduled task registration, cached lists, write checks, names."""
import errno
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

import pytest

import plugin as plugin_module
from plugin import Plugin
import test_upstream_issues as shared

db = shared.db  # the fake-Dispatcharr fixture


class TestEmptyBrackets:
    @pytest.mark.parametrize("raw,expected", [
        ("The Covenant [4K]", ("The Covenant", None)),
        ("Heat (4K) (1995)", ("Heat", 1995)),
        ("(500) Days of Summer (2009)", ("(500) Days of Summer", 2009)),
        ("[REC] 2 (2009)", ("[REC] 2", 2009)),
    ])
    def test_names(self, raw, expected):
        assert Plugin()._extract_clean_name_and_year(raw) == expected


class TestPrepareRoot:
    def test_ok(self, tmp_path):
        root = tmp_path / "Movies"
        assert Plugin()._prepare_root(str(root)) is None
        assert root.is_dir() and os.listdir(root) == []

    def test_cannot_create(self, tmp_path, monkeypatch):
        def deny(path, exist_ok=False):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        monkeypatch.setattr(plugin_module.os, "makedirs", deny)
        msg = Plugin()._prepare_root("/VOD/Movies")
        assert msg.startswith("Can't create /VOD/Movies: Permission denied.")
        assert "docker-compose.yml" in msg

    def test_cannot_write(self, tmp_path, monkeypatch):
        real_open = open

        def deny(path, *a, **k):
            if ".vod2mlib-write-test" in str(path):
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return real_open(path, *a, **k)
        monkeypatch.setattr("builtins.open", deny)
        msg = Plugin()._prepare_root(str(tmp_path))
        assert msg.startswith(f"Can't write to {tmp_path}: Permission denied.")
        assert f"user {os.getuid()}" in msg

    def test_generate_stops_before_starting(self, db, tmp_path, monkeypatch):
        db["movies"][:] = [shared.movie(1, "Heat", 1995)]
        monkeypatch.setattr(Plugin, "_prepare_root", lambda self, root: "Can't write to X")
        result, _ = shared.run_movies(Plugin(), shared.base_settings(tmp_path))
        assert result == {"status": "error", "message": "Can't write to X"}


class TestRepeatedWriteFailures:
    def test_stops_after_limit(self, db, tmp_path, monkeypatch):
        db["movies"][:] = [shared.movie(i, f"Film {i}", 2000) for i in range(1, 101)]

        def deny(self, path, content):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        monkeypatch.setattr(Plugin, "_write_if_different_preserve_times", deny)
        settings = shared.base_settings(tmp_path, prune_removed=True)
        result, log = shared.run_movies(Plugin(), settings)
        assert result["status"] == "error"
        assert result["errors"] == Plugin.WRITE_FAILURE_LIMIT
        assert result["scanned"] == Plugin.WRITE_FAILURE_LIMIT
        assert "Stopped after 20 write failures in a row" in result["message"]

    def test_odd_title_errors_dont_stop_the_run(self, db, tmp_path, monkeypatch):
        db["movies"][:] = [shared.movie(i, f"Film {i}", 2000) for i in range(1, 41)]

        def name_too_long(self, path, content):
            raise OSError(errno.ENAMETOOLONG, "File name too long", path)
        monkeypatch.setattr(Plugin, "_write_if_different_preserve_times", name_too_long)
        result, _ = shared.run_movies(Plugin(), shared.base_settings(tmp_path))
        assert result["status"] == "ok" and result["errors"] == 40


class TestProgressLine:
    def test_counts_scanned_of_total(self, db, tmp_path):
        db["movies"][:] = [shared.movie(1, "Heat", 1995)]
        _, log = shared.run_movies(Plugin(), shared.base_settings(tmp_path))
        assert "[1 of 1] Heat (1995)" in log.text()


class TestListCache:
    def setup_method(self):
        Plugin._list_cache.clear()

    def teardown_method(self):
        Plugin._list_cache.clear()

    def test_counts_once_within_ttl(self, monkeypatch):
        calls = []
        monkeypatch.setattr(Plugin, "_query_category_counts", lambda self: calls.append(1) or {"A": [1, 0]})
        p = Plugin()
        assert p._category_counts() == {"A": [1, 0]}
        assert p._category_counts() == {"A": [1, 0]}
        assert len(calls) == 1

    def test_expires(self, monkeypatch):
        calls = []
        monkeypatch.setattr(Plugin, "_query_vod_accounts", lambda self: calls.append(1) or [])
        monkeypatch.setattr(Plugin, "LIST_CACHE_SECONDS", 0)
        Plugin()._vod_accounts()
        Plugin()._vod_accounts()
        assert len(calls) == 2


class TestScheduledTask:
    def test_hands_off_to_newest_module(self, monkeypatch):
        newest = types.ModuleType(plugin_module.__name__)
        newest._vod2mlib_run_scheduled = lambda action, settings: ("newest", action, settings)
        monkeypatch.setitem(sys.modules, plugin_module.__name__, newest)
        assert plugin_module._vod2mlib_scheduled_rescan("rescan_all", {"a": 1}) == ("newest", "rescan_all", {"a": 1})

    def test_falls_back_to_own_code(self, monkeypatch):
        monkeypatch.setitem(sys.modules, plugin_module.__name__, types.ModuleType("empty"))
        monkeypatch.setattr(plugin_module, "_vod2mlib_run_scheduled", lambda a, s: "own")
        assert plugin_module._vod2mlib_scheduled_rescan() == "own"

    def test_registers_only_once(self, monkeypatch):
        registered = []
        fake_celery = types.ModuleType("celery")
        fake_celery.current_app = types.SimpleNamespace(tasks={})

        def shared_task(name):
            def decorate(fn):
                registered.append(name)
                fake_celery.current_app.tasks[name] = fn
                return fn
            return decorate
        fake_celery.shared_task = shared_task
        monkeypatch.setitem(sys.modules, "celery", fake_celery)
        plugin_module._vod2mlib_register_scheduled_task()
        plugin_module._vod2mlib_register_scheduled_task()
        assert registered == [Plugin.SCHEDULED_TASK_CELERY_NAME]


class TestLanguageAcrossProviders:
    @pytest.mark.parametrize("title,category,expected", [
        ("EN - Heat", "", ("en", "title")),
        ("EN: Heat", "", ("en", "title")),
        ("UK - Heat", "", ("en", "title")),
        ("US - Heat", "", ("en", "title")),
        ("UA - Film", "", ("uk", "title")),
        ("Heat (1995)", "EN | Action", ("en", "category")),
        ("Heat", "[ES] Accion", ("es", "category")),
        ("Heat", "Movies | FR", ("fr", "category")),
        ("Heat", "ENGLISH MOVIES", ("en", "category")),
        ("Heat", "LATINO | Accion", ("es", "category")),
        ("ES - Amelie", "EN | Action", ("es", "title")),
        ("Heat", "4K Movies", (None, None)),
        ("Heat", "Action - HD", (None, None)),
        ("Heat", "", (None, None)),
        ("CSI: Miami", "", (None, None)),
    ])
    def test_detect(self, title, category, expected):
        assert Plugin()._detect_language(title, category) == expected

    def test_colon_form_keeps_longer_words(self):
        assert Plugin()._extract_clean_name_and_year("CSI: Miami (2002)") == ("CSI: Miami", 2002)
        assert Plugin()._extract_clean_name_and_year("EN: Heat (1995)") == ("Heat", 1995)

    @pytest.mark.parametrize("code,keep,expected", [
        ("en", False, True), ("es", False, False), (None, False, False), (None, True, True)])
    def test_untagged_setting(self, code, keep, expected):
        assert Plugin()._matches_language_filter(code, ["en"], keep) is expected

    def test_category_fallback_generates(self, db, tmp_path):
        heat = shared.movie(1, "Heat", 1995, category="EN | Action")
        amelie = shared.movie(2, "Amelie", 2001, category="FR | Drame")
        db["movies"][:] = [heat, amelie]
        result, _ = shared.run_movies(Plugin(), shared.base_settings(tmp_path, language_sync=["en"]))
        assert result["created_strm"] == 1 and result["lang_filtered"] == 1

    def test_keep_untagged(self, db, tmp_path):
        db["movies"][:] = [shared.movie(1, "Heat", 1995, category="Action")]
        settings = shared.base_settings(tmp_path, language_sync=["en"], language_untagged="keep")
        result, _ = shared.run_movies(Plugin(), settings)
        assert result["created_strm"] == 1

    def test_hint_when_nothing_matches(self, db, tmp_path):
        db["movies"][:] = [shared.movie(i, f"Film {i}", 2000, category="Action") for i in range(1, 4)]
        result, log = shared.run_movies(Plugin(), shared.base_settings(tmp_path, language_sync=["en"]))
        assert result["created_strm"] == 0
        assert "No movie matched Only these languages" in result["message"]
        assert "Titles with no language" in log.text("warning")

    def test_no_hint_when_some_match(self, db, tmp_path):
        db["movies"][:] = [shared.movie(1, "EN - Heat", 1995), shared.movie(2, "Amelie", 2001)]
        result, _ = shared.run_movies(Plugin(), shared.base_settings(tmp_path, language_sync=["en"]))
        assert "No movie matched" not in result["message"]


class TestLeadingQualityTag:
    @pytest.mark.parametrize("raw,expected", [
        ("4K: Overdose (2022)", ("Overdose", 2022)),
        ("4KDV: Through My Window: Across the Sea (2023)",
         ("Through My Window: Across the Sea", 2023)),
        ("Movie 4K DV (2020)", ("Movie", 2020)),
        ("...And Justice for All (1979)", ("...And Justice for All", 1979)),
        ("CSI: Miami", ("CSI: Miami", None)),
        ("#WorstChristmasEver (2025)", ("#WorstChristmasEver", 2025)),
    ])
    def test_folder_names(self, raw, expected):
        assert Plugin()._extract_clean_name_and_year(raw) == expected

    def test_nfo_title(self):
        p = Plugin()
        assert p._clean_nfo_title("4KDV: Through My Window: Across the Sea (2023)") == \
            "Through My Window: Across the Sea"
        assert p._clean_nfo_title("4K: Overdose (2022)") == "Overdose"


class TestCategoryColonTags:
    @pytest.mark.parametrize("category,expected", [
        ("ESP: DOCUMENTALES [1080p]", "es"),
        ("ENG: Action", "en"),
        ("FRA: Films", "fr"),
        ("DE: FILME 1990-2023 [1080p]", "de"),
        ("SCAN: NORDIC", None),
        ("WWE: Raw", None),
        ("Drama", None),
        ("4K Movies", None),
    ])
    def test_category(self, category, expected):
        assert Plugin()._language_from_category(category) == expected

    def test_title_colon_is_not_a_tag(self):
        # Only categories read 3+ letter colon tags; "ENG: ..." titles are rare
        # and "CSI: Miami" style names are common.
        assert Plugin()._detect_language("CSI: Miami", "Drama") == (None, None)

    def test_spanish_category_dropped_with_keep_untagged(self):
        p = Plugin()
        code, _ = p._detect_language("Expedition: Saving Our Seas (2026)",
                                     "ESP: DOCUMENTALES [1080p]")
        assert code == "es"
        assert not p._matches_language_filter(code, {"en"}, keep_untagged=True)
