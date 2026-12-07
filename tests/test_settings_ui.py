"""The settings page: sections, dropdowns, saved values and progress."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

import pytest

from plugin import Plugin
import test_upstream_issues as shared

Log, base_settings, movie, run_movies = shared.Log, shared.base_settings, shared.movie, shared.run_movies
db = shared.db  # the fake-Dispatcharr fixture, shared with test_upstream_issues

ROOT = os.path.dirname(os.path.dirname(__file__))


def manifest():
    with open(os.path.join(ROOT, "plugin.json"), encoding="utf-8") as f:
        return json.load(f)


def field(fields, field_id):
    return next(f for f in fields if f["id"] == field_id)


class TestLayout:
    def test_manifest_version_and_capabilities(self):
        m = manifest()
        assert m["manifest_version"] == 1
        assert m["min_dispatcharr_version"] == "v0.34.0"
        assert set(m["capabilities"]) == {"background_tasks", "filesystem_write", "outbound_network"}

    def test_every_setting_is_in_a_declared_section(self):
        sections = {f["id"] for f in Plugin.fields if f["type"] == "section"}
        for f in Plugin.fields:
            if f["type"] != "section":
                assert f.get("section") in sections, f["id"]

    def test_no_info_headers_left(self):
        assert not [f["id"] for f in Plugin.fields if f["type"] == "info"]

    def test_help_text_is_short(self):
        long_ones = [f["id"] for f in Plugin.fields if len(f.get("help_text", "")) > 200]
        assert not long_ones

    def test_core_sections_open_the_rest_collapsed(self):
        collapsed = {f["id"]: f.get("collapsed", False) for f in Plugin.fields if f["type"] == "section"}
        assert not any(collapsed[s] for s in ("sec_setup", "sec_movies", "sec_series", "sec_schedule"))
        assert all(collapsed[s] for s in ("sec_filters", "sec_naming", "sec_nfo", "sec_sync", "sec_advanced"))

    def test_saved_setting_ids_kept(self):
        ids = {f["id"] for f in Plugin.fields}
        for kept in ("dispatcharr_url", "root_folder", "series_root_folder", "batch_size", "series_batch_size",
                     "refresh_existing", "schedule_cron", "schedule_timezone", "schedule_target",
                     "category_filter", "category_exclude", "strip_provider_tags", "title_strip_prefixes",
                     "name_from_tmdb", "tmdb_api_key", "tmdb_language", "title_tag", "prune_removed",
                     "external_movie_libraries", "external_series_libraries", "omit_stream_id"):
            assert kept in ids, kept

    def test_tmdb_key_is_hidden(self):
        assert field(Plugin.fields, "tmdb_api_key")["input_type"] == "password"

    def test_long_running_actions_are_async(self):
        asynchronous = {a["id"] for a in Plugin.actions if a.get("async")}
        assert asynchronous == {"generate_movies", "generate_series", "rescan_all", "rewrite_nfos"}

    def test_no_bracket_prefixes_in_action_labels(self):
        assert not [a["label"] for a in Plugin.actions if a["label"].startswith("[")]

    def test_destructive_actions_ask_first(self):
        for action_id in ("cleanup_movies", "cleanup_series", "rewrite_nfos", "remove_schedule", "rescan_all"):
            action = next(a for a in Plugin.actions if a["id"] == action_id)
            assert action["confirm"]["required"], action_id

    def test_schedule_targets_still_valid_actions(self):
        action_ids = {a["id"] for a in Plugin.actions}
        assert Plugin()._valid_schedule_targets() <= action_ids


class TestGetFields:
    def test_saved_value_outside_the_list_is_kept(self):
        fields = Plugin().get_fields({"settings": {"schedule_timezone": "Asia/Kathmandu", "tmdb_language": "eu-ES"}})
        tz = field(fields, "schedule_timezone")["options"]
        assert {"value": "Asia/Kathmandu", "label": "Asia/Kathmandu (saved)"} in tz
        assert any(o["value"] == "eu-ES" for o in field(fields, "tmdb_language")["options"])

    def test_class_fields_not_modified(self):
        before = json.dumps(Plugin.fields, sort_keys=True)
        Plugin().get_fields({"settings": {"schedule_timezone": "Asia/Kathmandu"}})
        assert json.dumps(Plugin.fields, sort_keys=True) == before

    def test_old_language_filter_becomes_the_default(self):
        fields = Plugin().get_fields({"settings": {"language_filter": "es, xx"}})
        f = field(fields, "language_sync")
        assert f["default"] == ["es", "xx"]
        assert any(o["value"] == "xx" for o in f["options"])

    def test_saved_multiselect_not_overridden(self):
        fields = Plugin().get_fields({"settings": {"language_filter": "es", "language_sync": ["en"]}})
        assert field(fields, "language_sync")["default"] == []

    def test_errors_fall_back_to_class_fields(self):
        assert Plugin().get_fields({"settings": "not a dict"}) == Plugin.fields

    def test_manifest_matches_class(self):
        m = manifest()
        assert m["fields"] == Plugin.fields
        assert m["actions"] == Plugin.actions


class TestLanguageFilter:
    @pytest.mark.parametrize("settings,expected", [
        ({}, []),
        ({"language_filter": "ES, en"}, ["es", "en"]),
        ({"language_sync": ["ES", "en"]}, ["es", "en"]),
        ({"language_sync": [], "language_filter": "es"}, []),
        ({"language_sync": ["fr"], "language_filter": "es"}, ["fr"]),
    ])
    def test_codes(self, settings, expected):
        assert Plugin()._language_filter_codes(settings) == expected

    def test_multiselect_filters_movies(self, db, tmp_path):
        db["movies"][:] = [movie(1, "ES - Amelie", 2001), movie(2, "EN - Heat", 1995)]
        result, _ = run_movies(Plugin(), base_settings(tmp_path, language_sync=["es"]))
        assert result["lang_filtered"] == 1
        assert os.path.isdir(tmp_path / "Movies" / "Amelie (2001)")
        assert not os.path.isdir(tmp_path / "Movies" / "Heat (1995)")


class TestProgress:
    def test_generate_reports_progress(self, db, tmp_path):
        db["movies"][:] = [movie(i, f"Film {i}", 2000) for i in range(1, 251)]
        calls = []
        plugin = Plugin()
        plugin.run("generate_movies", {}, {
            "logger": Log(), "settings": base_settings(tmp_path),
            "report_progress": lambda pct, msg: calls.append((pct, msg)),
        })
        assert calls[0] == (40, "Movies: 100 of 250 checked")
        assert calls[-1] == (80, "Movies: 200 of 250 checked")

    def test_no_callback_is_fine(self, db, tmp_path):
        db["movies"][:] = [movie(i, f"Film {i}", 2000) for i in range(1, 120)]
        plugin = Plugin()
        result = plugin.run("generate_movies", {}, {"logger": Log(), "settings": base_settings(tmp_path)})
        assert result["status"] == "ok"

    def test_callback_errors_are_ignored(self):
        plugin = Plugin()
        plugin._progress_cb = lambda *a: (_ for _ in ()).throw(RuntimeError("ui gone"))
        plugin._progress(0.5, "x")


class TestProviders:
    ACCOUNTS = [(1, "Alpha IPTV", True), (2, "Beta TV", False)]

    def test_field_is_a_multiselect_in_filters(self):
        f = field(Plugin.fields, "providers")
        assert (f["type"], f["section"], f["default"]) == ("multiselect", "sec_filters", [])

    def test_options_come_from_dispatcharr(self, monkeypatch):
        monkeypatch.setattr(Plugin, "_vod_accounts", lambda self: TestProviders.ACCOUNTS)
        options = field(Plugin().get_fields({"settings": {}}), "providers")["options"]
        assert options == [{"value": "1", "label": "Alpha IPTV"}, {"value": "2", "label": "Beta TV (inactive)"}]

    def test_removed_provider_still_shown(self, monkeypatch):
        monkeypatch.setattr(Plugin, "_vod_accounts", lambda self: TestProviders.ACCOUNTS)
        options = field(Plugin().get_fields({"settings": {"providers": ["1", "9"]}}), "providers")["options"]
        assert {"value": "9", "label": "Provider #9, no longer in Dispatcharr"} in options

    def test_no_database_means_no_options(self):
        # Outside Dispatcharr (and while the plugin is disabled) there's no DB.
        assert field(Plugin().get_fields({"settings": {}}), "providers")["options"] == []

    @pytest.mark.parametrize("value,expected", [
        (None, []), ([], []), (["1", "2"], [1, 2]), ("3", [3]), (["x", "4"], [4]),
    ])
    def test_provider_ids(self, value, expected):
        assert Plugin()._provider_ids({"providers": value}) == expected

    def test_query_filter(self):
        calls = []

        class Q:
            def filter(self, **kw):
                calls.append(kw)
                return self
        q = Q()
        assert Plugin()._apply_provider_filter(q, []) is q and not calls
        Plugin()._apply_provider_filter(q, [1, 2])
        assert calls == [{"m3u_account_id__in": [1, 2]}]

    def test_generate_only_writes_chosen_providers(self, db, tmp_path, monkeypatch):
        def filtering(self, *args, **kwargs):
            ids = kwargs.get("m3u_account_id__in")
            if ids is None:
                return self
            return shared.FakeQS([r for r in self.items if r.m3u_account.id in ids])
        monkeypatch.setattr(shared.FakeQS, "filter", filtering)
        other = shared.NS(id=2, is_active=True)
        heat = movie(1, "Heat", 1995)
        dune = movie(2, "Dune", 2021)
        dune.m3u_account = other
        db["movies"][:] = [heat, dune]
        run_movies(Plugin(), base_settings(tmp_path, providers=["2"]))
        assert sorted(os.listdir(tmp_path / "Movies")) == ["Dune (2021)"]


class TestCategoryDropdowns:
    COUNTS = {"EN | Action": [10, 2], "FR | Drame": [3, 0], "FOR ADULTS": [5, 0]}

    def test_fields(self):
        ids = [f["id"] for f in Plugin.fields if f.get("section") == "sec_filters"]
        assert ids == ["providers", "categories_include", "categories_exclude", "language_sync", "language_untagged"]
        assert field(Plugin.fields, "category_filter")["section"] == "sec_advanced"
        assert field(Plugin.fields, "category_exclude")["section"] == "sec_advanced"

    def test_options_from_catalogue(self, monkeypatch):
        monkeypatch.setattr(Plugin, "_category_counts", lambda self: TestCategoryDropdowns.COUNTS)
        fields = Plugin().get_fields({"settings": {"categories_exclude": ["Gone"]}})
        inc = field(fields, "categories_include")["options"]
        assert inc == [{"value": "EN | Action", "label": "EN | Action (12)"},
                       {"value": "FOR ADULTS", "label": "FOR ADULTS (5)"},
                       {"value": "FR | Drame", "label": "FR | Drame (3)"}]
        exc = field(fields, "categories_exclude")["options"]
        assert {"value": "Gone", "label": "Gone (not in the catalogue now)"} in exc
        assert not any(o["value"] == "Gone" for o in inc)

    def test_query(self):
        calls = []

        class Q:
            def filter(self, **kw):
                calls.append(("filter", kw))
                return self

            def exclude(self, **kw):
                calls.append(("exclude", kw))
                return self
        q = Q()
        assert Plugin()._apply_category_names(q, [], []) is q and not calls
        Plugin()._apply_category_names(q, ["A"], ["B"])
        assert calls == [("filter", {"category__name__in": ["A"]}), ("exclude", {"category__name__in": ["B"]})]

    @pytest.mark.parametrize("name,args,expected", [
        ("EN | Action", ([], [], set(), set()), True),
        ("EN | Action", ([], [], {"EN | Action"}, set()), True),
        ("FR | Drame", ([], [], {"EN | Action"}, set()), False),
        ("FOR ADULTS", ([], [], set(), {"FOR ADULTS"}), False),
        ("", ([], [], set(), {"FOR ADULTS"}), True),
        ("", ([], [], {"EN | Action"}, set()), False),
        ("EN | Action", (["en"], [], {"FR | Drame"}, set()), False),
        ("EN | Kids", (["en"], ["en | k"], set(), set()), False),
    ])
    def test_passes(self, name, args, expected):
        assert Plugin()._category_passes(name, *args) is expected


class TestMinimumYear:
    @pytest.mark.parametrize("value,expected", [
        (None, 0), ("", 0), (0, 0), ("2000", 2000), (2000.0, 2000), ("abc", 0), (-5, 0)])
    def test_parse(self, value, expected):
        assert Plugin()._min_year({"min_movie_year": value}, "min_movie_year") == expected

    def test_title_year(self):
        p = Plugin()
        assert p._title_year(shared.NS(year=1995, name="Heat")) == 1995
        assert p._title_year(shared.NS(year=None, name="Heat (1995)")) == 1995
        assert p._title_year(shared.NS(year=None, name="Heat")) is None

    def test_fields(self):
        assert field(Plugin.fields, "min_movie_year")["section"] == "sec_movies"
        assert field(Plugin.fields, "min_series_year")["section"] == "sec_series"

    def test_movies(self, db, tmp_path):
        db["movies"][:] = [movie(1, "Old", 1980), movie(2, "New", 2010), movie(3, "Undated (2005)", None),
                           movie(4, "No Year", None)]
        result, _ = run_movies(Plugin(), base_settings(tmp_path, min_movie_year=2000))
        assert result["year_filtered"] == 1
        assert sorted(d for d in os.listdir(tmp_path / "Movies") if not d.startswith(".")) == [
            "New (2010)", "No Year", "Undated (2005)"]

    def test_series(self, db, tmp_path):
        db["series"][:] = [shared.series(1, "Old Show", 1990), shared.series(2, "New Show", 2020)]
        db["episodes"][1] = [shared.episode(1, 1, 1, "A")]
        db["episodes"][2] = [shared.episode(2, 1, 1, "B")]
        result, _ = shared.run_series(Plugin(), base_settings(tmp_path, min_series_year=2015))
        assert result["year_filtered"] == 1
        assert os.listdir(tmp_path / "Series") == ["New Show (2020)"]


class TestSchedulePresets:
    @pytest.mark.parametrize("settings,expected", [
        ({}, "0 3 * * *"),
        ({"schedule_cron": "15 4 * * *"}, "15 4 * * *"),
        ({"schedule_when": "0 */6 * * *", "schedule_cron": "15 4 * * *"}, "0 */6 * * *"),
        ({"schedule_when": "custom", "schedule_cron": "15 4 * * *"}, "15 4 * * *"),
        ({"schedule_when": "custom", "schedule_cron": ""}, "0 3 * * *"),
    ])
    def test_cron(self, settings, expected):
        assert Plugin()._schedule_cron(settings) == expected

    @pytest.mark.parametrize("saved,expected", [
        ({}, "0 3 * * *"),
        ({"schedule_cron": "0 */12 * * *"}, "0 */12 * * *"),
        ({"schedule_cron": "15 4 * * *"}, "custom"),
        ({"schedule_cron": "15 4 * * *", "schedule_when": "0 5 * * *"}, "0 3 * * *"),
    ])
    def test_default_follows_old_cron(self, saved, expected):
        assert field(Plugin().get_fields({"settings": saved}), "schedule_when")["default"] == expected

    def test_presets_are_valid_cron(self):
        for option in field(Plugin.fields, "schedule_when")["options"]:
            if option["value"] != "custom":
                assert len(Plugin()._parse_cron(option["value"])) == 5

    def test_when_comes_before_custom_cron(self):
        ids = [f["id"] for f in Plugin.fields if f.get("section") == "sec_schedule"]
        assert ids == ["schedule_when", "schedule_cron", "schedule_timezone", "schedule_target"]


class FakeHTTP:
    def __init__(self, status=204, error=None):
        self.calls, self.status, self.error = [], status, error

    def __call__(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers or {}, body))
        if self.error:
            raise self.error
        return self.status, ""


class TestAfterRunSettings:
    def test_section_and_secrets(self):
        assert field(Plugin.fields, "sec_after")["collapsed"] is True
        assert field(Plugin.fields, "media_server_token")["input_type"] == "password"
        assert field(Plugin.fields, "discord_webhook_url")["input_type"] == "password"
        ids = [f["id"] for f in Plugin.fields if f.get("section") == "sec_after"]
        assert ids == ["media_server_type", "media_server_url", "media_server_token",
                       "discord_webhook_url", "discord_post_mode"]

    def test_test_actions(self):
        ids = [a["id"] for a in Plugin.actions]
        assert "test_media_server" in ids and "test_discord" in ids
        assert ids[-2:] == ["cleanup_movies", "cleanup_series"]


class TestMediaServer:
    @pytest.mark.parametrize("kind,purpose,method,path", [
        ("jellyfin", "test", "GET", "/System/Info"),
        ("jellyfin", "scan", "POST", "/Library/Refresh"),
        ("emby", "test", "GET", "/emby/System/Info"),
        ("emby", "scan", "POST", "/emby/Library/Refresh"),
        ("channels", "test", "GET", "/dvr"),
        ("channels", "scan", "PUT", "/dvr/scanner/scan"),
        ("kodi", "scan", "POST", "/jsonrpc"),
    ])
    def test_requests(self, kind, purpose, method, path):
        name, m, url, headers, body = Plugin()._media_server_request(
            {"media_server_type": kind, "media_server_url": "http://host:1/", "media_server_token": "k"}, purpose)
        assert (m, url) == (method, "http://host:1" + path)

    def test_jellyfin_and_emby_send_the_key(self):
        _, _, _, h, _ = Plugin()._media_server_request(
            {"media_server_type": "jellyfin", "media_server_url": "h", "media_server_token": "abc"}, "scan")
        assert h["X-Emby-Token"] == "abc" and 'Token="abc"' in h["Authorization"]

    def test_kodi_basic_auth_and_method(self):
        _, _, url, h, body = Plugin()._media_server_request(
            {"media_server_type": "kodi", "media_server_url": "kodi:8080", "media_server_token": "kodi:pw"}, "scan")
        assert url == "http://kodi:8080/jsonrpc"
        assert h["Authorization"] == "Basic a29kaTpwdw=="
        assert body["method"] == "VideoLibrary.Scan"

    def test_off(self):
        assert Plugin()._media_server_request({}, "scan") is None
        assert Plugin()._call_media_server({}, "scan")[0] is None

    @pytest.mark.parametrize("http,ok,words", [
        (FakeHTTP(204), True, "rescanning"),
        (FakeHTTP(401), False, "refused the key"),
        (FakeHTTP(500), False, "HTTP 500"),
        (FakeHTTP(error=OSError("refused")), False, "didn't answer"),
    ])
    def test_outcomes(self, http, ok, words):
        p = Plugin()
        p._http = http
        result, message = p._call_media_server(
            {"media_server_type": "emby", "media_server_url": "http://e:8096"}, "scan")
        assert result is ok and words in message

    def test_empty_address(self):
        ok, message = Plugin()._call_media_server({"media_server_type": "emby"}, "test")
        assert ok is False and "address is empty" in message

    def test_action(self):
        p = Plugin()
        p._http = FakeHTTP(200)
        r = p._test_media_server({"media_server_type": "jellyfin", "media_server_url": "http://j"}, Log())
        assert r == {"status": "ok", "message": "Jellyfin answered."}


class TestRunTotals:
    def test_movies(self):
        t = Plugin()._run_totals("generate_movies", {"status": "ok", "created_strm": 3, "errors": 1,
                                                     "pruned": {"strm": 2}, "external_removed": 1})
        assert (t["movies_added"], t["removed"], t["errors"], t["failed"]) == (3, 3, 1, False)

    def test_rescan(self):
        t = Plugin()._run_totals("rescan_all", {"status": "ok", "movies": {"created_strm": 1},
                                                "series": {"episodes_created": 5, "series_processed": 2,
                                                           "nfo_rewritten": 4}})
        assert (t["movies_added"], t["episodes_added"], t["series_with_new"], t["nfo_rewritten"]) == (1, 5, 2, 4)

    def test_error_result(self):
        assert Plugin()._run_totals("generate_series", {"status": "error"})["failed"] is True


class TestAfterRun:
    SETTINGS = {"media_server_type": "jellyfin", "media_server_url": "http://j:8096", "media_server_token": "k",
                "discord_webhook_url": "https://discord.example/webhook"}

    def run_after(self, result, action="generate_movies", **settings):
        p = Plugin()
        p._http = FakeHTTP(204)
        p._after_run(action, result, {**self.SETTINGS, **settings}, Log(), 75)
        return p._http.calls

    def test_changes_rescan_and_post(self):
        calls = self.run_after({"status": "ok", "message": "Created 2", "created_strm": 2})
        assert [c[1] for c in calls] == ["http://j:8096/Library/Refresh", "https://discord.example/webhook"]
        embed = calls[1][3]["embeds"][0]
        assert embed["title"] == "Generate movies"
        assert {"name": "Movies added", "value": "2", "inline": True} in embed["fields"]
        assert embed["footer"]["text"].endswith("took 1m 15s")
        assert embed["color"] == 0x2ECC71

    def test_no_changes_no_calls(self):
        assert self.run_after({"status": "ok", "created_strm": 0}) == []

    def test_every_run_posts_without_rescan(self):
        calls = self.run_after({"status": "ok", "created_strm": 0}, discord_post_mode="every")
        assert [c[1] for c in calls] == ["https://discord.example/webhook"]

    def test_errors_mode(self):
        calls = self.run_after({"status": "ok", "created_strm": 4}, discord_post_mode="errors")
        assert [c[1] for c in calls] == ["http://j:8096/Library/Refresh"]
        calls = self.run_after({"status": "ok", "created_strm": 0, "errors": 2}, discord_post_mode="errors")
        assert calls[-1][3]["embeds"][0]["color"] == 0xE67E22

    def test_failed_run_posts_red_and_skips_rescan(self):
        calls = self.run_after({"status": "error", "message": "boom", "created_strm": 1})
        assert [c[1] for c in calls] == ["https://discord.example/webhook"]
        assert calls[0][3]["embeds"][0]["color"] == 0xE74C3C

    def test_network_errors_never_raise(self):
        p = Plugin()
        p._http = FakeHTTP(error=OSError("down"))
        p._after_run("generate_movies", {"status": "ok", "created_strm": 1}, self.SETTINGS, Log(), 1)

    def test_through_run(self, db, tmp_path):
        db["movies"][:] = [movie(1, "Heat", 1995)]
        p = Plugin()
        p._http = FakeHTTP(204)
        result = p.run("generate_movies", {}, {"logger": Log(), "settings": base_settings(tmp_path, **self.SETTINGS)})
        assert result["status"] == "ok"
        assert [c[0] for c in p._http.calls] == ["POST", "POST"]

    def test_discord_test_action(self):
        p = Plugin()
        p._http = FakeHTTP(204)
        r = p._test_discord({"discord_webhook_url": "https://discord.example/w"}, Log())
        assert r["status"] == "ok" and p._http.calls[0][3]["embeds"][0]["title"] == "Test message"
        assert Plugin()._test_discord({}, Log())["status"] == "error"
