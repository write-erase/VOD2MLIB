"""Tests for the fixes to upstream issues #13, #14 (PR #15 follow-up), #16,
#19 and #21.

The generate/prune tests run the real _generate_movies / _generate_series
against a stand-in for Dispatcharr's `apps.vod` models and a temp folder.
"""
import datetime
import json
import os
import sys
import types
import urllib.error
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest

from plugin import Plugin, _TmdbNamer


class Log:
    def __init__(self):
        self.lines = []

    def _add(self, level, msg, *args):
        self.lines.append((level, (msg % args) if args else msg))

    def info(self, msg, *a, **k):
        self._add("info", msg, *a)

    def warning(self, msg, *a, **k):
        self._add("warning", msg, *a)

    def error(self, msg, *a, **k):
        self._add("error", msg, *a)

    def text(self, level=None):
        return "\n".join(m for lv, m in self.lines if level in (None, lv))


@pytest.fixture
def p():
    return Plugin()


def configured(settings=None, log=None):
    plugin = Plugin()
    plugin._configure_run(settings or {}, log or Log())
    return plugin


# ---------------------------------------------------------------------------
# Fake Dispatcharr models
# ---------------------------------------------------------------------------

class FakeQS:
    def __init__(self, items):
        self.items = list(items)

    def select_related(self, *a):
        return self

    def filter(self, *a, **k):
        return self

    def exclude(self, *a, **k):
        return self

    def order_by(self, *a):
        return self

    def count(self):
        return len(self.items)

    def iterator(self):
        return iter(self.items)

    def __iter__(self):
        return iter(self.items)


class EpisodeManager:
    def __init__(self, by_series):
        self.by_series = by_series

    def filter(self, m3u_account=None, episode__series=None, **k):
        return FakeQS(self.by_series.get(episode__series.uuid, []))


ACCOUNT = NS(id=1, is_active=True)


def movie(uuid, name, year=None, tmdb="", imdb="", category="Movies"):
    m = NS(id=uuid, uuid=uuid, name=name, year=year, tmdb_id=tmdb, imdb_id=imdb,
           description="", rating="", genre="Drama", logo=None)
    return NS(movie=m, category=NS(name=category) if category else None,
              stream_id=7, m3u_account=ACCOUNT)


def series(uuid, name, year=None, tmdb="", imdb="", category="TV"):
    s = NS(id=uuid, uuid=uuid, name=name, year=year, tmdb_id=tmdb, imdb_id=imdb,
           description="", rating="", genre="Drama", logo=None)
    return NS(pk=uuid, series=s, category=NS(name=category) if category else None,
              m3u_account=ACCOUNT, external_series_id=uuid,
              custom_properties={"episodes_fetched": True},
              last_episode_refresh=datetime.datetime.now(datetime.timezone.utc))


def episode(series_uuid, season, number, name=""):
    e = NS(uuid=f"{series_uuid}-{season}-{number}", name=name, season_number=season,
           episode_number=number, description="", rating="", tmdb_id="", imdb_id="",
           air_date=None, duration_secs=0)
    return NS(episode=e, stream_id=9)


@pytest.fixture
def db(monkeypatch):
    """Install fake apps.vod.{models,tasks}; returns a dict to fill."""
    state = {"movies": [], "series": [], "episodes": {}}
    models = types.ModuleType("apps.vod.models")
    models.M3UMovieRelation = NS(objects=NS(select_related=lambda *a: FakeQS(state["movies"])))
    models.M3USeriesRelation = NS(objects=NS(select_related=lambda *a: FakeQS(state["series"])))
    models.M3UEpisodeRelation = NS(objects=EpisodeManager(state["episodes"]))
    tasks = types.ModuleType("apps.vod.tasks")
    tasks.refresh_series_episodes = lambda **k: None
    apps = types.ModuleType("apps")
    vod = types.ModuleType("apps.vod")
    for name, mod in (("apps", apps), ("apps.vod", vod), ("apps.vod.models", models), ("apps.vod.tasks", tasks)):
        monkeypatch.setitem(sys.modules, name, mod)
    return state


def base_settings(tmp_path, **extra):
    s = {
        "root_folder": str(tmp_path / "Movies"),
        "series_root_folder": str(tmp_path / "Series"),
        "dispatcharr_url": "http://10.0.0.2:9191",
        "batch_size": "all",
        "series_batch_size": "all",
        "refresh_existing": True,
    }
    s.update(extra)
    return s


def files_under(root):
    out = []
    for dirpath, _, names in os.walk(root):
        for n in names:
            out.append(os.path.relpath(os.path.join(dirpath, n), root))
    return sorted(out)


# ---------------------------------------------------------------------------
# #21 (a) provider tag stripping
# ---------------------------------------------------------------------------

class TestProviderTags:
    @pytest.mark.parametrize("raw,expected", [
        ("-TOP - The Accountant (2016)", ("The Accountant", 2016)),
        ("4K-TOP - Dune (2021)", ("Dune", 2021)),
        ("-AMZ - Reacher (2022)", ("Reacher", 2022)),
        ("-D+ - Selenkay (2024)", ("Selenkay", 2024)),
        ("SHWT - Langer (2025)", ("Langer", 2025)),
        ("-TOP - EN - Heat (1995)", ("Heat", 1995)),
        ("4K-TOP - -D+ - Loki (2021)", ("Loki", 2021)),
    ])
    def test_builtin_strips_folder_names(self, raw, expected):
        plugin = configured({"strip_provider_tags": True})
        name, year = plugin._extract_clean_name_and_year(raw)
        assert name == expected[0]
        if expected[1]:
            assert year == expected[1]

    def test_hawkeye_keeps_its_country(self):
        # The first (YYYY) wins for folder names, so "(US)" stays.
        plugin = configured({"strip_provider_tags": True})
        assert plugin._extract_clean_name_and_year("-D+ - Hawkeye (US) (2021)") == ("Hawkeye (US)", 2021)

    @pytest.mark.parametrize("title", [
        "TOP GUN", "Top Gun - Maverick", "AC-130", "X-Men", "M - Eine Stadt sucht einen Mörder",
        "NCIS - Los Angeles", "Hulu Originals", "WALL-E",
    ])
    def test_builtin_leaves_real_titles(self, title):
        plugin = configured({"strip_provider_tags": True})
        assert plugin._strip_provider_tags(title) == title

    def test_off_by_default(self, p):
        assert p._strip_provider_tags("-TOP - Heat") == "-TOP - Heat"
        assert p._extract_clean_name_and_year("-TOP - Heat (1995)")[0].startswith("-TOP")

    def test_custom_literal_prefix_is_case_sensitive_and_bounded(self):
        plugin = configured({"title_strip_prefixes": "VIP, -XYZ -"})
        assert plugin._strip_provider_tags("VIP| Heat") == "Heat"
        assert plugin._strip_provider_tags("VIP - Heat") == "Heat"
        assert plugin._strip_provider_tags("VIPER") == "VIPER"
        assert plugin._strip_provider_tags("Vip Heat") == "Vip Heat"
        assert plugin._strip_provider_tags("-XYZ - Heat") == "Heat"

    def test_custom_regex_matches_anywhere(self):
        plugin = configured({"title_strip_prefixes": r"re:\s*\[MULTI\]"})
        assert plugin._strip_provider_tags("Heat [MULTI] (1995)") == "Heat (1995)"

    def test_regex_quantifier_comma_is_not_a_separator(self):
        plugin = configured({"title_strip_prefixes": r"re:^[A-Z]{2,4}\+ , VIP"})
        assert plugin._strip_provider_tags("ABC+ Heat") == "Heat"
        assert plugin._strip_provider_tags("VIP Heat") == "Heat"

    def test_invalid_regex_is_ignored_with_warning(self):
        log = Log()
        plugin = configured({"title_strip_prefixes": "re:([, VIP"}, log)
        assert "Ignoring invalid title regex" in log.text("warning")
        assert plugin._strip_provider_tags("VIP Heat") == "Heat"

    def test_never_strips_to_nothing(self):
        plugin = configured({"title_strip_prefixes": "re:.*"})
        assert plugin._strip_provider_tags("Heat") == "Heat"

    def test_nfo_title_and_episode_title(self):
        plugin = configured({"strip_provider_tags": True})
        assert plugin._clean_nfo_title("-D+ - Selenkay", 2024) == "Selenkay"
        assert plugin._clean_title("SHWT - Langer - S01E01 - Pilot") == "Langer - S01E01 - Pilot"

    def test_language_detection_sees_past_tags(self):
        plugin = configured({"strip_provider_tags": True})
        assert plugin._extract_language_prefix("-TOP - ES - Amelie") == "es"

    def test_movie_folder(self, tmp_path):
        plugin = configured({"strip_provider_tags": True})
        m = movie(1, "-TOP - Heat", year=1995, tmdb="949").movie
        folder, strm, name, year = plugin._movie_target_paths(m, str(tmp_path), append_tmdb_id=True)
        assert os.path.basename(folder) == "Heat (1995) {tmdb-949}"
        assert strm == "Heat (1995).strm"


class TestBracketTags:
    def test_numeric_parens_are_a_title_not_a_tag(self, p):
        assert p._extract_clean_name_and_year("(500) Days of Summer (2009)") == ("(500) Days of Summer", 2009)
        assert p._clean_nfo_title("(500) Days of Summer", 2009) == "(500) Days of Summer"

    def test_letter_tags_still_stripped(self, p):
        assert p._extract_clean_name_and_year("[4K] Dune (2021)") == ("Dune", 2021)
        assert p._extract_clean_name_and_year("(ES) Amelie (2001)") == ("Amelie", 2001)
        assert p._extract_language_prefix("(ES) Amelie") == "es"

    def test_rec_survives(self, p):
        assert p._extract_clean_name_and_year("[REC] 2 (2009)")[0] == "[REC] 2"


# ---------------------------------------------------------------------------
# #21 (b) TMDB naming
# ---------------------------------------------------------------------------

def fake_tmdb(responses):
    calls = []

    def fetch(url, headers):
        calls.append((url, headers))
        r = responses[url.split("?")[0].rsplit("/", 2)[-2] + "/" + url.split("?")[0].rsplit("/", 1)[-1]]
        if isinstance(r, Exception):
            raise r
        return r
    return fetch, calls


def http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, None)


class TestTmdbNamer:
    def test_lookup_and_cache(self, tmp_path):
        fetch, calls = fake_tmdb({"movie/949": {"title": "Heat", "release_date": "1995-12-15"}})
        cache = str(tmp_path / ".vod2mlib" / "tmdb.json")
        namer = _TmdbNamer("abc123", "en-US", cache, Log(), fetch)
        assert namer.lookup("movie", "949") == ("Heat", 1995)
        assert namer.lookup("movie", "949") == ("Heat", 1995)
        assert len(calls) == 1
        assert "api_key=abc123" in calls[0][0] and "language=en-US" in calls[0][0]
        namer.save()
        again = _TmdbNamer("abc123", "en-US", cache, Log(), lambda *a: pytest.fail("refetched"))
        assert again.lookup("movie", "949") == ("Heat", 1995)

    def test_bearer_token(self):
        fetch, calls = fake_tmdb({"tv/88329": {"name": "Hawkeye", "first_air_date": "2021-11-24"}})
        namer = _TmdbNamer("eyJhbGciOi.token", None, None, Log(), fetch)
        assert namer.lookup("tv", "88329") == ("Hawkeye", 2021)
        assert calls[0][1]["Authorization"] == "Bearer eyJhbGciOi.token"
        assert "api_key" not in calls[0][0]

    def test_404_cached_as_miss(self):
        fetch, calls = fake_tmdb({"movie/1": http_error(404)})
        namer = _TmdbNamer("k", None, None, Log(), fetch)
        assert namer.lookup("movie", "1") is None
        assert namer.lookup("movie", "1") is None
        assert len(calls) == 1

    def test_bad_key_disables(self):
        fetch, calls = fake_tmdb({"movie/1": http_error(401), "movie/2": {"title": "X"}})
        log = Log()
        namer = _TmdbNamer("k", None, None, log, fetch)
        assert namer.lookup("movie", "1") is None
        assert namer.lookup("movie", "2") is None
        assert len(calls) == 1
        assert "rejected the API key" in log.text("error")

    def test_network_failure_not_cached(self):
        state = {"fail": True}

        def fetch(url, headers):
            if state["fail"]:
                raise OSError("timeout")
            return {"title": "Heat", "release_date": "1995"}
        namer = _TmdbNamer("k", None, None, Log(), fetch)
        assert namer.lookup("movie", "949") is None
        state["fail"] = False
        assert namer.lookup("movie", "949") == ("Heat", 1995)

    def test_gives_up_after_repeated_failures(self):
        namer = _TmdbNamer("k", None, None, Log(), lambda *a: (_ for _ in ()).throw(OSError("down")))
        for i in range(_TmdbNamer.MAX_FAILURES):
            namer.lookup("movie", str(i))
        assert namer.disabled


class TestTmdbNaming:
    def plugin(self, responses):
        plugin = Plugin()
        fetch, _ = fake_tmdb(responses)
        plugin._tmdb = _TmdbNamer("k", None, None, Log(), fetch)
        return plugin

    def test_series_folder_uses_tmdb_title(self, tmp_path):
        plugin = self.plugin({"tv/256248": {"name": "Langer", "first_air_date": "2025-03-01"}})
        s = series(1, "SHWT - Langer (2025)", tmdb="256248").series
        folder, name, year = plugin._series_target_folder(s, str(tmp_path), append_tmdb_id=True)
        assert os.path.basename(folder) == "Langer (2025) {tmdb-256248}"

    def test_movie_name_and_nfo_from_tmdb(self, tmp_path):
        plugin = self.plugin({"movie/603": {"title": "The Matrix", "release_date": "1999-03-30"}})
        m = movie(1, "|EN| Matrix 4K", year=None, tmdb="603").movie
        folder, strm, name, year = plugin._movie_target_paths(m, str(tmp_path))
        assert (os.path.basename(folder), strm) == ("The Matrix (1999)", "The Matrix (1999).strm")
        nfo = plugin._generate_nfo(m, "Movies")
        assert "<title>The Matrix</title>" in nfo and "<year>1999</year>" in nfo

    def test_falls_back_without_id(self, tmp_path):
        plugin = self.plugin({})
        m = movie(1, "Heat", year=1995).movie
        assert os.path.basename(plugin._movie_target_paths(m, str(tmp_path))[0]) == "Heat (1995)"

    def test_configure_without_key_warns(self):
        log = Log()
        plugin = configured({"name_from_tmdb": True}, log)
        assert plugin._tmdb is None
        assert "TMDB API key" in log.text("warning")

    def test_configure_with_key_puts_cache_in_state_dir(self, tmp_path):
        (tmp_path / "Movies").mkdir()
        plugin = configured({"name_from_tmdb": True, "tmdb_api_key": "k",
                             "root_folder": str(tmp_path / "Movies")})
        assert plugin._tmdb.cache_path == str(tmp_path / "Movies" / ".vod2mlib" / "tmdb-names.json")


# ---------------------------------------------------------------------------
# #19 title tag
# ---------------------------------------------------------------------------

class TestTitleTag:
    def test_suffix_default(self):
        plugin = configured({"title_tag": "[VOD]"})
        nfo = plugin._generate_nfo(movie(1, "Heat", year=1995).movie, "Movies")
        assert "<title>Heat [VOD]</title>" in nfo
        assert "<tag>VOD</tag>" in nfo

    def test_prefix_on_tvshow(self):
        plugin = configured({"title_tag": "[VOD]", "title_tag_position": "prefix"})
        nfo = plugin._generate_tvshow_nfo(series(1, "Loki", year=2021).series, "TV")
        assert "<title>[VOD] Loki</title>" in nfo
        assert "<tag>VOD</tag>" in nfo

    def test_folder_names_unchanged(self, tmp_path):
        plugin = configured({"title_tag": "[VOD]"})
        m = movie(1, "Heat", year=1995).movie
        assert os.path.basename(plugin._movie_target_paths(m, str(tmp_path))[0]) == "Heat (1995)"

    def test_no_tag_no_change(self, p):
        nfo = p._generate_nfo(movie(1, "Heat", year=1995).movie, "Movies")
        assert "<title>Heat</title>" in nfo and "<tag>" not in nfo

    def test_episode_nfo_untouched(self):
        plugin = configured({"title_tag": "[VOD]"})
        assert "[VOD]" not in plugin._generate_episode_nfo(episode(1, 1, 1, "Pilot").episode)


# ---------------------------------------------------------------------------
# #16 remove dropped titles
# ---------------------------------------------------------------------------

def run_movies(plugin, settings, **kw):
    plugin._configure_run(settings, Log())
    log = Log()
    return plugin._generate_movies(settings, log, **kw), log


def run_series(plugin, settings):
    plugin._configure_run(settings, Log())
    log = Log()
    return plugin._generate_series(settings, log), log


class TestPruneMovies:
    def test_removes_dropped_movie_keeps_user_files(self, db, tmp_path, p):
        settings = base_settings(tmp_path, prune_removed=True)
        db["movies"][:] = [movie(i, f"Film {i}", 2000 + i) for i in range(1, 6)]
        run_movies(p, settings)
        root = tmp_path / "Movies"
        (root / "Film 2 (2002)" / "poster.jpg").write_text("mine")
        db["movies"][:] = [m for m in db["movies"] if m.movie.uuid not in (2, 3)]

        result, log = run_movies(p, settings, refresh_urls=True)
        assert result["pruned"]["strm"] == 2
        assert not (root / "Film 3 (2003)").exists()
        assert files_under(root / "Film 2 (2002)") == ["poster.jpg"]
        assert (root / "Film 1 (2001)" / "Film 1 (2001).strm").exists()

    def test_off_by_default(self, db, tmp_path, p):
        settings = base_settings(tmp_path)
        db["movies"][:] = [movie(1, "A", 2001), movie(2, "B", 2002)]
        run_movies(p, settings)
        db["movies"].pop()
        result, _ = run_movies(p, settings)
        assert result["pruned"] is None
        assert (tmp_path / "Movies" / "B (2002)" / "B (2002).strm").exists()

    def test_skipped_when_batch_cut_short(self, db, tmp_path, p):
        settings = base_settings(tmp_path, prune_removed=True)
        db["movies"][:] = [movie(i, f"F{i}", 2000) for i in range(1, 4)]
        run_movies(p, settings)
        (tmp_path / "Movies" / "Stale (1999)").mkdir()
        (tmp_path / "Movies" / "Stale (1999)" / "Stale (1999).strm").write_text("x")
        settings["batch_size"] = "10"
        db["movies"][:] = [movie(i, f"G{i}", 2000) for i in range(1, 30)]
        result, log = run_movies(p, settings)
        assert result["pruned"]["skipped"]
        assert (tmp_path / "Movies" / "Stale (1999)" / "Stale (1999).strm").exists()

    def test_refuses_mass_deletion(self, db, tmp_path, p):
        settings = base_settings(tmp_path, prune_removed=True)
        db["movies"][:] = [movie(i, f"F{i}", 2000) for i in range(1, 31)]
        run_movies(p, settings)
        db["movies"][:] = db["movies"][:5]
        result, log = run_movies(p, settings)
        assert result["pruned"]["refused"]
        assert "REFUSED" in log.text("warning")
        assert len([f for f in files_under(tmp_path / "Movies") if f.endswith(".strm")]) == 30

    def test_renamed_folder_old_copy_removed(self, db, tmp_path, p):
        # Turning on tag stripping renames; the old folder is pruned.
        settings = base_settings(tmp_path, prune_removed=True)
        db["movies"][:] = [movie(i, f"F{i}", 2000) for i in range(1, 6)] + [movie(9, "-TOP - Heat", 1995)]
        run_movies(p, settings)
        assert (tmp_path / "Movies" / "-TOP - Heat (1995)").exists()
        settings["strip_provider_tags"] = True
        run_movies(p, settings, refresh_urls=True)
        assert not (tmp_path / "Movies" / "-TOP - Heat (1995)").exists()
        assert (tmp_path / "Movies" / "Heat (1995)" / "Heat (1995).strm").exists()


class TestPruneSeries:
    def setup_db(self, db):
        db["series"][:] = [series(i, f"Show {i}", 2010 + i) for i in range(1, 6)]
        for i in range(1, 6):
            db["episodes"][i] = [episode(i, 1, n, f"Ep {n}") for n in (1, 2, 3)]

    def test_removes_dropped_series_and_episodes(self, db, tmp_path, p):
        settings = base_settings(tmp_path, prune_removed=True)
        self.setup_db(db)
        run_series(p, settings)
        root = tmp_path / "Series"
        assert (root / "Show 2 (2012)" / "tvshow.nfo").exists()

        db["series"][:] = [s for s in db["series"] if s.series.uuid != 2]
        db["episodes"][1] = db["episodes"][1][:2]  # S01E03 dropped
        result, log = run_series(p, settings)
        assert result["pruned"]["strm"] == 4
        assert not (root / "Show 2 (2012)").exists()
        assert sorted(os.listdir(root / "Show 1 (2011)" / "Season 01")) == [
            "Show 1 - S01E01 - Ep 1.nfo", "Show 1 - S01E01 - Ep 1.strm",
            "Show 1 - S01E02 - Ep 2.nfo", "Show 1 - S01E02 - Ep 2.strm"]

    def test_series_with_no_episodes_is_protected(self, db, tmp_path, p):
        settings = base_settings(tmp_path, prune_removed=True)
        self.setup_db(db)
        run_series(p, settings)
        db["episodes"][3] = []  # a fetch hiccup, not a removal
        run_series(p, settings)
        assert len(os.listdir(tmp_path / "Series" / "Show 3 (2013)" / "Season 01")) == 6

    def test_non_refresh_run_keeps_existing_series(self, db, tmp_path, p):
        settings = base_settings(tmp_path, prune_removed=True, refresh_existing=False)
        self.setup_db(db)
        run_series(p, settings)
        result, _ = run_series(p, settings)
        assert result["series_processed"] == 0
        assert len(files_under(tmp_path / "Series")) == 5 * 7


# ---------------------------------------------------------------------------
# #13 external library skip-list
# ---------------------------------------------------------------------------

def make_external(tmp_path):
    ext = tmp_path / "external"
    (ext / "movies" / "Heat (1995)").mkdir(parents=True)
    (ext / "movies" / "Heat (1995)" / "Heat.nfo").write_text(
        '<?xml version="1.0"?><movie><title>Heat</title><uniqueid type="tmdb">949</uniqueid></movie>')
    (ext / "movies" / "Alien (1979) {tmdb-348}").mkdir()
    (ext / "movies" / "Old").mkdir()
    (ext / "movies" / "Old" / "Old.nfo").write_text("<movie><imdbid>tt0111161</imdbid></movie>")
    (ext / "movies" / "Old" / "episode.nfo").write_text(
        "<episodedetails><uniqueid type='tmdb'>555</uniqueid></episodedetails>")
    (ext / "tv" / "Maxine").mkdir(parents=True)
    (ext / "tv" / "Maxine" / "tvshow.nfo").write_text("<tvshow><tmdbid>229254</tmdbid></tvshow>")
    (ext / "tv" / "Dark [tmdbid-70523]").mkdir()
    return ext


class TestExternalIndex:
    def test_reads_nfos_and_tags(self, tmp_path, p):
        ext = make_external(tmp_path)
        idx = p._build_external_index([str(ext / "movies")], "movies", [], Log())
        assert idx["tmdb"] == {"949", "348"}
        assert idx["imdb"] == {"tt0111161"}
        tv = p._build_external_index([str(ext / "tv")], "series", [], Log())
        assert tv["tmdb"] == {"229254", "70523"}

    def test_refuses_own_output_root(self, tmp_path, p):
        log = Log()
        idx = p._build_external_index([str(tmp_path)], "movies", [str(tmp_path / "Movies")], log)
        assert idx["titles"] == 0
        assert "overlaps the plugin's own output" in log.text("error")

    def test_index_saved_and_reused(self, tmp_path, p):
        ext = make_external(tmp_path)
        (tmp_path / "Movies").mkdir()
        settings = base_settings(tmp_path, external_movie_libraries=str(ext / "movies"))
        p._scan_external_libraries(settings, Log())
        saved = tmp_path / "Movies" / ".vod2mlib" / "external-movies.json"
        assert json.loads(saved.read_text())["tmdb"] == ["348", "949"]
        fresh = Plugin()
        fresh._build_external_index = lambda *a: pytest.fail("rebuilt")
        assert fresh._external_index(settings, "movies", Log())["tmdb"] == {"348", "949"}


class TestExternalSkip:
    def test_movie_skipped_and_old_output_removed(self, db, tmp_path, p):
        ext = make_external(tmp_path)
        settings = base_settings(tmp_path)
        db["movies"][:] = [movie(1, "Heat", 1995, tmdb="949"), movie(2, "Shawshank", 1994, imdb="tt0111161"),
                           movie(3, "Dune", 2021, tmdb="438631")]
        run_movies(p, settings)
        assert (tmp_path / "Movies" / "Heat (1995)").exists()
        before = files_under(ext)

        settings["external_movie_libraries"] = str(ext / "movies")
        result, log = run_movies(Plugin(), settings)
        assert result["external_skipped"] == 2 and result["external_removed"] == 2
        assert [f for f in files_under(tmp_path / "Movies") if not f.startswith(".vod2mlib")] == ["Dune (2021)/Dune (2021).nfo", "Dune (2021)/Dune (2021).strm"]
        assert files_under(ext) == before

    def test_series_skipped_whole(self, db, tmp_path, p):
        ext = make_external(tmp_path)
        settings = base_settings(tmp_path)
        db["series"][:] = [series(1, "Maxine", 2024, tmdb="229254"), series(2, "Loki", 2021, tmdb="84958")]
        db["episodes"][1] = [episode(1, 1, 1, "One")]
        db["episodes"][2] = [episode(2, 1, 1, "Glorious")]
        run_series(p, settings)
        assert (tmp_path / "Series" / "Maxine (2024)" / "Season 01").exists()

        settings["external_series_libraries"] = str(ext / "tv")
        result, _ = run_series(Plugin(), settings)
        assert result["external_skipped"] == 1 and result["external_removed"] == 1
        assert not (tmp_path / "Series" / "Maxine (2024)").exists()
        assert (tmp_path / "Series" / "Loki (2021)" / "tvshow.nfo").exists()


# ---------------------------------------------------------------------------
# Rewrite NFO files
# ---------------------------------------------------------------------------

class TestRewriteNfo:
    def test_existing_nfos_rewritten_only_on_request(self, db, tmp_path, p):
        settings = base_settings(tmp_path)
        db["movies"][:] = [movie(1, "Heat", 1995)]
        db["series"][:] = [series(1, "Loki", 2021)]
        db["episodes"][1] = [episode(1, 1, 1, "Glorious")]
        run_movies(p, settings)
        run_series(p, settings)
        settings["title_tag"] = "[VOD]"
        movie_nfo = tmp_path / "Movies" / "Heat (1995)" / "Heat (1995).nfo"
        show_nfo = tmp_path / "Series" / "Loki (2021)" / "tvshow.nfo"

        run_movies(p, settings, refresh_urls=True)
        assert "[VOD]" not in movie_nfo.read_text()

        result, _ = run_movies(p, settings, refresh_urls=True, rewrite_nfo=True)
        assert result["rewritten_nfo"] == 1
        assert "<title>Heat [VOD]</title>" in movie_nfo.read_text()
        again, _ = run_movies(p, settings, refresh_urls=True, rewrite_nfo=True)
        assert again["rewritten_nfo"] == 0

        result, _ = run_series(p, {**settings, "_rewrite_nfo": True})
        assert result["nfo_rewritten"] == 1
        assert "<title>Loki [VOD]</title>" in show_nfo.read_text()

    def test_action_dispatches(self, monkeypatch, p):
        seen = {}
        monkeypatch.setattr(p, "_rescan_all", lambda s, l, rewrite_nfo=False: seen.setdefault("rw", rewrite_nfo) or {"status": "ok"})
        p.run("rewrite_nfos", {}, {"logger": Log(), "settings": {}})
        assert seen["rw"] is True


class TestManifest:
    def test_new_settings_and_actions_in_both_manifests(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "plugin.json"), encoding="utf-8") as f:
            manifest = json.load(f)
        assert [x["id"] for x in manifest["fields"]] == [x["id"] for x in Plugin.fields]
        assert [x["id"] for x in manifest["actions"]] == [x["id"] for x in Plugin.actions]
        assert manifest["version"] == Plugin.version
