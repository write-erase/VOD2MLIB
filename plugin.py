"""
VOD to Media Library — Dispatcharr VOD .strm Generator Plugin
(slug: vod2mlib)
v2.1.1 (write-erase fork, based on upstream v1.18.1) — provider-tag stripping and TMDB naming (#21), NFO title tag
          (#19), removal of dropped titles (#16), external-library
          skip-list (#13), language features from PR #15 (#14).

MIT License
Copyright (c) 2025-2026 shedunraid (original author)
Copyright (c) 2026 R3XCHRIS (downstream maintainer, fork)
Upstream:   https://github.com/shedunraid/VOD2MLIB
This fork:  https://github.com/R3XCHRIS/VOD2MLIB
"""
import copy
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Any
from concurrent.futures import ThreadPoolExecutor, as_completed


class _TmdbNamer:
    """Looks up a title's official TMDB name and year, with a cache on disk.

    Used by the `Name folders from TMDB` setting (#21). Dispatcharr only
    stores the provider's name for a title, which is where junk like
    `-D+ - Hawkeye (US)` comes from; TMDB has the clean one. Every answer
    (including "TMDB has no such id") is cached in the output root, so each
    id is requested once, ever, and a later outage can't flip folder names.

    Requests go one at a time, MIN_INTERVAL apart. A 401/403 (bad key)
    or a run of network failures disables lookups for the rest of the run;
    titles then fall back to the cleaned provider name.
    """

    API_BASE = "https://api.themoviedb.org/3"
    MIN_INTERVAL = 0.05
    TIMEOUT = 10
    MAX_FAILURES = 10

    def __init__(self, api_key, language, cache_path, logger, fetch=None):
        self.api_key = (api_key or "").strip()
        self.language = (language or "").strip() or "en-US"
        self.cache_path = cache_path
        self.logger = logger
        self._fetch = fetch or self._http_get
        self._lock = threading.Lock()
        self._last = 0.0
        self.disabled = False
        self.failures = 0
        self.requests = 0
        self.dirty = False
        self.cache = self._load()

    def _load(self):
        if not self.cache_path:
            return {}
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self):
        if not (self.dirty and self.cache_path):
            return
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.cache, f, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self.cache_path)
            self.dirty = False
        except OSError as e:
            self.logger.warning("Could not save TMDB name cache %s: %s", self.cache_path, e)

    def _http_get(self, url, headers):
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=self.TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _request(self, kind, tmdb_id):
        params = {"language": self.language}
        headers = {"Accept": "application/json"}
        # A v4 "API Read Access Token" is a JWT (starts eyJ); a v3 key is 32 hex.
        if self.api_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            params["api_key"] = self.api_key
        url = f"{self.API_BASE}/{kind}/{tmdb_id}?{urllib.parse.urlencode(params)}"
        wait = self._last + self.MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            self.requests += 1
            return self._fetch(url, headers)
        finally:
            self._last = time.monotonic()

    def lookup(self, kind, tmdb_id):
        """(title, year) for a TMDB `movie` or `tv` id, or None."""
        key = f"{kind}:{tmdb_id}:{self.language}"
        with self._lock:
            if key in self.cache:
                hit = self.cache[key]
                return (hit.get("title"), hit.get("year")) if hit else None
            if self.disabled:
                return None
            try:
                data = self._request(kind, tmdb_id)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    self.cache[key] = None
                    self.dirty = True
                    return None
                if e.code in (401, 403):
                    self.disabled = True
                    self.logger.error(
                        "TMDB rejected the API key (HTTP %s). Folder names fall back "
                        "to the provider title for this run. Check `TMDB API key`.", e.code)
                    return None
                return self._failed(kind, tmdb_id, e)
            except Exception as e:  # network, timeout, bad JSON
                return self._failed(kind, tmdb_id, e)
            self.failures = 0
            title = (data.get("title" if kind == "movie" else "name") or "").strip()
            date = str(data.get("release_date" if kind == "movie" else "first_air_date") or "")
            year = int(date[:4]) if date[:4].isdigit() else None
            self.cache[key] = {"title": title, "year": year} if title else None
            self.dirty = True
            return (title, year) if title else None

    def _failed(self, kind, tmdb_id, err):
        # Not cached: the next run retries.
        self.failures += 1
        self.logger.warning("TMDB lookup failed for %s/%s: %s", kind, tmdb_id, err)
        if self.failures >= self.MAX_FAILURES:
            self.disabled = True
            self.logger.error(
                "TMDB lookups failed %d times in a row; giving up for this run. "
                "Affected titles use the provider name until a later run.", self.failures)
        return None


class Plugin:
    """Generate .strm files for VOD movies from Dispatcharr."""
    
    name = "VOD to Media Library"
    version = "2.1.1"
    help_url = "https://github.com/R3XCHRIS/VOD2MLIB#readme"
    description = (
        "Convert Dispatcharr VODs into media-server-friendly .strm files, with "
        "optional NFO metadata, batch processing, and a cron-driven auto-rescan."
    )

    # Tunables
    MAX_WORKERS = 3
    LOG_EVERY = 50
    LOG_FIRST_N = 10
    MAX_FILENAME_LEN = 200
    # Cap the category list printed by Scan — catalogues can have hundreds.
    SCAN_CATEGORY_LIMIT = 40

    # Episode fetches go straight to the provider (one get_series_info call
    # per series), so a rescan over a big catalogue used to send thousands of
    # them back to back and got accounts rate-limited (#18). Fetches now run
    # one at a time with a gap between them, and a rescan only fetches series
    # whose provider `last_modified` is newer than our last fetch.
    EPISODE_FETCH_MIN_INTERVAL = 0.5
    # Providers that send no usable `last_modified` get re-checked this often.
    EPISODE_RECHECK_FALLBACK_HOURS = 168
    # Allowance for clock skew between the provider and Dispatcharr.
    EPISODE_CHANGE_SLACK_SECONDS = 3600
    _provider_fetch_lock = threading.Lock()
    _provider_fetch_last = 0.0

    # Schedule task identity (django-celery-beat row name + Celery task name)
    SCHEDULE_TASK_NAME = "vod2mlib.auto_rescan"
    SCHEDULED_TASK_CELERY_NAME = "vod2mlib.scheduled_rescan"

    # The legacy default Dispatcharr URL — a placeholder that must NOT be
    # shipped into .strm files. We reject it explicitly to catch users who
    # forgot to click Save after editing the URL field.
    PLACEHOLDER_DISPATCHARR_URL = "http://192.168.99.11:9191"

    # File suffixes the plugin writes (used by cleanup and skip logic)
    _PLUGIN_FILE_SUFFIXES = ('.strm', '.nfo')

    # Hidden folder in each output root for the plugin's own state (TMDB name
    # cache, external-library index). Media servers skip dot-folders.
    STATE_DIR = ".vod2mlib"

    # `Remove titles the provider dropped` (#16) refuses to delete more than
    # this share of a library's .strm files in one run: a provider outage or
    # a half-synced catalogue looks exactly like "everything was removed".
    # Libraries smaller than PRUNE_GUARD_MIN_FILES aren't guarded.
    PRUNE_MAX_FRACTION = 0.5
    PRUNE_GUARD_MIN_FILES = 20

    # External-library index (#13): IDs read from Kodi/Jellyfin/Emby NFOs
    # and from {tmdb-123} / [tmdbid-123] / {imdb-tt123} path tags.
    _NFO_UNIQUEID_RE = re.compile(
        r'<uniqueid\b[^>]*\btype\s*=\s*["\']?(tmdb|imdb)["\']?[^>]*>\s*([^<\s]+)\s*</uniqueid>',
        re.IGNORECASE)
    _NFO_LEGACY_ID_RE = re.compile(
        r'<(tmdbid|imdbid|imdb_id|imdb)>\s*([^<\s]+)\s*</\1>', re.IGNORECASE)
    _NFO_PLAIN_ID_RE = re.compile(r'<id>\s*(tt\d+)\s*</id>', re.IGNORECASE)
    _PATH_ID_TAG_RE = re.compile(
        r'[\{\[](tmdb|tmdbid|imdb|imdbid)[-=](tt\d+|\d+)[\}\]]', re.IGNORECASE)
    _NFO_ROOT_RE = {
        "movies": re.compile(r'<movie[\s>]', re.IGNORECASE),
        "series": re.compile(r'<tvshow[\s>]', re.IGNORECASE),
    }
    EXTERNAL_NFO_READ_BYTES = 256 * 1024

    # Language / provider tag prefixes stripped from titles and category names.
    # Handles the formats providers actually use, each guarded against eating
    # real titles (see issue #3):
    #   * "EN - Title"  — dash, any 2-3 letter code. Requires whitespace BEFORE
    #     the dash so "AC-130" / "MI-5" are preserved.
    #   * "EN| Title"   — pipe, any 2-3 letter code (a leading pipe is never a
    #     real title, so any code is safe here).
    #   * "EN Title"    — bare space, restricted to "EN" ONLY so real titles
    #     like "IT Chapter Two", "UP (2009)", "ED TV" survive.
    #   * "▪NL▪ Title"  — bullet-wrapped code, e.g. ▪NL▪ / ▪MULTIG▪ (any 2-8
    #     letters between marker symbols).
    _BULLET_CHARS = r'▪▫■□●○•·◦‣⁃︎️'
    # Provider quality/edition tags that lead a title, e.g. '4K-A+ Title',
    # 'A+ Title'. Only tokens containing '+' are stripped here: a leading '+'
    # token is never part of a real title, whereas letter-hyphen-letter forms
    # very much are ('X-Men', 'AC-130', 'MI-5'), so those are left alone.
    # Reported by @matrix26 (provider tags like 4K-A+, EN-TOP, AMZ).
    # Provider plus-tags: "A+ ", "4K-A+ ", "VIP+ ". Uppercase-only and a
    # MANDATORY trailing space, so real titles that merely contain a "+"
    # survive — "Love+War" and "Genera+ion" are both real films.
    _PROVIDER_PLUS_TAG_RE = re.compile(r'^[A-Z0-9]{1,6}(?:[-_][A-Z0-9]{1,6})*\+\s+')
    # The lookahead requires a letter inside the brackets: "[4K] Dune" and
    # "(ES) Amélie" are tags, but "(500) Days of Summer" is a real title.
    _LEADING_DELIM_TAG_RE = re.compile(r'^(?:[\[\(\|]\s*(?=[^\]\)\|]*[A-Za-z])([A-Za-z0-9][A-Za-z0-9 +\-]{0,9})\s*[\]\)\|]\s*)+')

    # Provider inventory/source tags that lead a title (#21), stripped when
    # `Strip provider tags from titles` is ON:
    #   * "-TOP - ", "-D+ - ", "-AMZ - "   — a leading dash is never a title.
    #   * "4K-TOP - ", "4K-A+ - "          — digit-led hyphenated token.
    #   * "SHWT - ", "DSNP | "             — a short list of known source
    #     tags. Uppercase and followed by a spaced dash or a pipe, so
    #     "Hulu Originals" or "TOP GUN" are untouched.
    _KNOWN_SOURCE_TAGS = (
        "SHWT", "AMZ", "AMZN", "NF", "NFLX", "DSNP", r"D\+", "HMAX", "HBO",
        "ATVP", r"ATV\+", "PCOK", "HULU", "PMTP", "TOP", "STAN", "CRAV",
    )
    _BUILTIN_PROVIDER_TAG_RE = re.compile(
        r'^(?:'
        r'-[A-Z0-9][A-Z0-9+]{0,5}(?:-[A-Z0-9+]{1,6})*\s*-\s+'
        r'|[0-9][A-Z0-9]{0,4}(?:-[A-Z0-9+]{1,6})+\s+-\s+'
        r'|(?:' + '|'.join(_KNOWN_SOURCE_TAGS) + r')(?:\s+-|\s*\|)\s+'
        r')'
    )

    # Per-run naming options, set by _configure_run from the settings. Class
    # defaults keep every helper usable (and testable) without a run.
    _title_strip_builtin = False
    _title_strip_custom = ()
    _title_tag = ""
    _title_tag_position = "suffix"
    _tmdb = None
    _EMPTY_DELIM_RE = re.compile(r'[\[\(]\s*[\]\)]')
    _LANGUAGE_PREFIX_RE = re.compile(
        r'^(?:'
        r'([A-Z]{2,3})\s+-\s*'                              # EN - Title
        r'|([A-Z]{2,3})\s*\|\s*'                            # EN| Title
        r'|(EN)\s+'                                         # EN Title (EN only)
        r'|([A-Z]{2}):\s+'                                  # EN: Title (two letters only)
        r'|[' + _BULLET_CHARS + r']+\s*([A-Za-z]{2,8})\s*[' + _BULLET_CHARS + r']+\s*'  # ▪NL▪ Title
        r')'
    )
    # Provider-token -> ISO 639-1 map for _extract_language_prefix. This is the
    # ONLY source of truth for what counts as a real language — there is no
    # "any 2-letter token passes through" fallback (v1.19.0 and earlier had
    # one; it was removed in v1.20.0 because it silently accepted junk like
    # "NF" (Netflix, a source label) as if it were a real ISO code — see
    # _NON_LANGUAGE_TOKENS below for tokens that look like a code but aren't).
    # Covers, in order:
    #   1. The full ISO 639-1 set (identity: "ES" -> "es", etc.) so any
    #      standard 2-letter code a provider uses resolves correctly.
    #   2. Common ISO 639-2 three-letter codes, including both
    #      bibliographic/terminology variants where they differ (e.g. GER/DEU
    #      both -> de) and other common shorthand providers actually use
    #      (ENG, JPN, TGL, HEB...).
    #   3. Provider-specific 2-letter overrides confirmed against a real
    #      multi-provider catalogue (see comment block below) — country-style
    #      shorthand that ISN'T a valid ISO 639-1 code itself (GR, AL, IR, PH,
    #      QC, DK), or a deliberate override of a technically-different ISO
    #      639-1 meaning where real-world evidence overwhelmingly says
    #      otherwise (SE).
    _LANGUAGE_CODE_MAP = {
        # --- ISO 639-1 identity (2-letter code -> itself) ---
        "AA": "aa", "AB": "ab", "AE": "ae", "AF": "af", "AK": "ak", "AM": "am",
        "AN": "an", "AR": "ar", "AS": "as", "AV": "av", "AY": "ay", "AZ": "az",
        "BA": "ba", "BE": "be", "BG": "bg", "BH": "bh", "BI": "bi", "BM": "bm",
        "BN": "bn", "BO": "bo", "BR": "br", "BS": "bs", "CA": "ca", "CE": "ce",
        "CH": "ch", "CO": "co", "CR": "cr", "CS": "cs", "CU": "cu", "CV": "cv",
        "CY": "cy", "DA": "da", "DE": "de", "DV": "dv", "DZ": "dz", "EE": "ee",
        "EL": "el", "EN": "en", "EO": "eo", "ES": "es", "ET": "et", "EU": "eu",
        "FA": "fa", "FF": "ff", "FI": "fi", "FJ": "fj", "FO": "fo", "FR": "fr",
        "FY": "fy", "GA": "ga", "GD": "gd", "GL": "gl", "GN": "gn", "GU": "gu",
        "GV": "gv", "HA": "ha", "HE": "he", "HI": "hi", "HO": "ho", "HR": "hr",
        "HT": "ht", "HU": "hu", "HY": "hy", "HZ": "hz", "IA": "ia", "ID": "id",
        "IE": "ie", "IG": "ig", "II": "ii", "IK": "ik", "IO": "io", "IS": "is",
        "IT": "it", "IU": "iu", "JA": "ja", "JV": "jv", "KA": "ka", "KG": "kg",
        "KI": "ki", "KJ": "kj", "KK": "kk", "KL": "kl", "KM": "km", "KN": "kn",
        "KO": "ko", "KR": "kr", "KS": "ks", "KU": "ku", "KV": "kv", "KW": "kw",
        "KY": "ky", "LA": "la", "LB": "lb", "LG": "lg", "LI": "li", "LN": "ln",
        "LO": "lo", "LT": "lt", "LU": "lu", "LV": "lv", "MG": "mg", "MH": "mh",
        "MI": "mi", "MK": "mk", "ML": "ml", "MN": "mn", "MR": "mr", "MS": "ms",
        "MT": "mt", "MY": "my", "NA": "na", "NB": "nb", "ND": "nd", "NE": "ne",
        "NG": "ng", "NL": "nl", "NN": "nn", "NO": "no", "NR": "nr", "NV": "nv",
        "NY": "ny", "OC": "oc", "OJ": "oj", "OM": "om", "OR": "or", "OS": "os",
        "PA": "pa", "PI": "pi", "PL": "pl", "PS": "ps", "PT": "pt", "QU": "qu",
        "RM": "rm", "RN": "rn", "RO": "ro", "RU": "ru", "RW": "rw", "SA": "sa",
        "SD": "sd", "SG": "sg", "SI": "si", "SK": "sk", "SL": "sl", "SM": "sm",
        "SN": "sn", "SO": "so", "SQ": "sq", "SR": "sr", "SS": "ss", "ST": "st",
        "SU": "su", "SV": "sv", "SW": "sw", "TA": "ta", "TE": "te", "TG": "tg",
        "TH": "th", "TI": "ti", "TK": "tk", "TL": "tl", "TN": "tn", "TO": "to",
        "TR": "tr", "TS": "ts", "TT": "tt", "TW": "tw", "TY": "ty", "UG": "ug",
        "UK": "uk", "UR": "ur", "UZ": "uz", "VE": "ve", "VI": "vi", "VO": "vo",
        "WA": "wa", "WO": "wo", "XH": "xh", "YI": "yi", "YO": "yo", "ZA": "za",
        "ZH": "zh", "ZU": "zu",
        # --- ISO 639-2 three-letter codes: bibliographic/terminology pairs
        # that differ from each other (both map to the same 639-1 code) ---
        "ALB": "sq", "SQI": "sq", "ARM": "hy", "HYE": "hy", "BAQ": "eu", "EUS": "eu",
        "BUR": "my", "MYA": "my", "CHI": "zh", "ZHO": "zh", "CZE": "cs", "CES": "cs",
        "DUT": "nl", "NLD": "nl", "FRE": "fr", "FRA": "fr", "GEO": "ka", "KAT": "ka",
        "GER": "de", "DEU": "de", "GRE": "el", "ELL": "el", "ICE": "is", "ISL": "is",
        "MAC": "mk", "MKD": "mk", "MAO": "mi", "MRI": "mi", "MAY": "ms", "MSA": "ms",
        "PER": "fa", "FAS": "fa", "RUM": "ro", "RON": "ro", "SLO": "sk", "SLK": "sk",
        "TIB": "bo", "BOD": "bo", "WEL": "cy", "CYM": "cy",
        # --- other common three-letter codes providers use as-is ---
        "ENG": "en", "SPA": "es", "ITA": "it", "POR": "pt", "RUS": "ru", "ARA": "ar",
        "HIN": "hi", "JPN": "ja", "KOR": "ko", "SWE": "sv", "NOR": "no", "DAN": "da",
        "FIN": "fi", "HUN": "hu", "BUL": "bg", "UKR": "uk", "POL": "pl", "TUR": "tr",
        "HEB": "he", "THA": "th", "VIE": "vi", "IND": "id", "TGL": "tl", "URD": "ur",
        "BEN": "bn", "TAM": "ta", "TEL": "te", "MAR": "mr", "GUJ": "gu", "KAN": "kn",
        "MAL": "ml", "PAN": "pa", "NEP": "ne", "SIN": "si", "CAT": "ca", "GLG": "gl",
        "ESP": "es",
        # --- provider-specific 2-letter overrides, confirmed against a real
        # multi-provider VOD catalogue by cross-checking actual titles AND
        # M3U category names (e.g. "IR - PERSIAN SUB/DUB" confirms IR; run
        # `[LIBRARY] Catalogue snapshot` to check yours if your provider's
        # codes differ) — NOT valid ISO 639-1 codes on their own, except SE ---
        "IR": "fa",  # "IR - PERSIAN SUB/DUB" / "IR - PERSIAN MOVIES" categories
        "GR": "el",  # "GR - ΚΙΝΗΜΑΤΟΓΡΑΦΟΣ" (Greek for "cinema")
        "IL": "he",  # Israeli-market catalogue (English titles, Hebrew dub/sub)
        "AL": "sq",  # "AL - ARKIVA", "AL - FILMA" (Albanian words) categories
        "PH": "tl",  # "PH - EVENTS" category; titles are Filipino-language
        "QC": "fr",  # "QC - DOCUMENTAIRE" category; titles are French (Quebec)
        "DK": "da",  # "NORDIC FILM" category; titles are Danish
        # DELIBERATE OVERRIDE: real ISO 639-1 "se" is Northern Sami, but this
        # catalogue's "SE -" prefix is unambiguously Sweden/Swedish (Swedish
        # titles, "SVENSKA" [Swedish] category) — if your provider genuinely
        # tags Northern Sami as SE, remove this override.
        "SE": "sv",
    }
    # Tokens the prefix regex matches that are NOT a single real language —
    # multi-audio/version markers, or provider shorthand confirmed (see
    # _LANGUAGE_CODE_MAP comment above) to mean something else entirely.
    # Better to write no <language> tag than a wrong one.
    # Country tags providers put where a language code would go. They win
    # over ISO 639-1: "UK - Title" is a British title, not Ukrainian (that's
    # "UA" on IPTV lists).
    _COUNTRY_LANGUAGE_TAGS = {
        "UK": "en", "GB": "en", "US": "en", "USA": "en", "AU": "en", "NZ": "en",
        "UA": "uk", "LATAM": "es", "LAT": "es", "MX": "es", "BR": "pt",
    }

    # Whole-word language names found in category names ("ENGLISH MOVIES",
    # "Español | Series", "LATINO"), for the category fallback.
    _LANGUAGE_NAME_WORDS = {
        "english": "en", "spanish": "es", "espanol": "es", "español": "es", "latino": "es",
        "castellano": "es", "french": "fr", "francais": "fr", "français": "fr",
        "german": "de", "deutsch": "de", "italian": "it", "italiano": "it",
        "portuguese": "pt", "portugues": "pt", "português": "pt", "brazilian": "pt",
        "dutch": "nl", "nederlands": "nl", "swedish": "sv", "svenska": "sv",
        "norwegian": "no", "norsk": "no", "danish": "da", "dansk": "da",
        "finnish": "fi", "suomi": "fi", "polish": "pl", "polski": "pl",
        "russian": "ru", "turkish": "tr", "turkce": "tr", "türkçe": "tr",
        "arabic": "ar", "persian": "fa", "farsi": "fa", "hebrew": "he",
        "hindi": "hi", "urdu": "ur", "punjabi": "pa", "tamil": "ta", "telugu": "te",
        "malayalam": "ml", "bengali": "bn", "chinese": "zh", "mandarin": "zh",
        "cantonese": "zh", "japanese": "ja", "korean": "ko", "thai": "th",
        "vietnamese": "vi", "indonesian": "id", "filipino": "tl", "tagalog": "tl",
        "greek": "el", "romanian": "ro", "hungarian": "hu", "czech": "cs",
        "slovak": "sk", "bulgarian": "bg", "croatian": "hr", "serbian": "sr",
        "albanian": "sq", "ukrainian": "uk",
    }
    _LANGUAGE_NAME_RE = re.compile(
        r"(?<![\w])(" + "|".join(sorted(map(re.escape, _LANGUAGE_NAME_WORDS), key=len, reverse=True))
        + r")(?![\w])", re.IGNORECASE)
    # "Movies | EN", "Action - FR": a code at the END of a category name.
    _CATEGORY_SUFFIX_RE = re.compile(r"[|\-–]\s*([A-Za-z]{2,5})\s*$")
    # "ESP: DOCUMENTALES", "ENG: Action". Category names only: in a title,
    # "CSI: Miami" is the name, not a tag.
    _CATEGORY_COLON_TAG_RE = re.compile(r"^\s*([A-Za-z]{2,5})\s*:\s")

    _NON_LANGUAGE_TOKENS = {
        "MULTI", "VO", "VOST", "VOSTFR", "DUAL", "SUB", "SUBS", "DUB",
        # Confirmed against real catalogue data — these look like language
        # codes but aren't, for THIS catalogue's actual usage:
        "NF",  # Netflix (a source label — titles are literal Netflix Originals)
        "AS",  # "Asia" region bucket (titles are a mix of Chinese/Japanese/Korean,
               # NOT the real ISO 639-1 "as" = Assamese)
        "IN",  # India — spans Hindi/Punjabi/Malayalam/Marathi/Tamil/Gujarati/
               # Kannada in this catalogue's own categories, no single language
        "PK",  # Pakistan — mixes Urdu- and Punjabi-associated categories
        "SC",  # Incoherent across totally unrelated categories in this
               # catalogue (German, Persian, Nordic, Bollywood) — not the real
               # ISO 639-1 "sc" = Sardinian for this provider's usage
    }
    # Full English names for every ISO 639-1 code above — used for the
    # nested-by-language subfolder and the Jellyfin "Multiple Versions"
    # filename suffix (see _movie_target_paths / _series_target_folder).
    # Falls back to the bare uppercased code for anything not listed here
    # (shouldn't happen for any code actually reachable via _LANGUAGE_CODE_MAP
    # above, since every value in that map is a key here).
    _LANGUAGE_DISPLAY_NAMES = {
        "aa": "Afar", "ab": "Abkhazian", "ae": "Avestan", "af": "Afrikaans",
        "ak": "Akan", "am": "Amharic", "an": "Aragonese", "ar": "Arabic",
        "as": "Assamese", "av": "Avaric", "ay": "Aymara", "az": "Azerbaijani",
        "ba": "Bashkir", "be": "Belarusian", "bg": "Bulgarian", "bh": "Bihari",
        "bi": "Bislama", "bm": "Bambara", "bn": "Bengali", "bo": "Tibetan",
        "br": "Breton", "bs": "Bosnian", "ca": "Catalan", "ce": "Chechen",
        "ch": "Chamorro", "co": "Corsican", "cr": "Cree", "cs": "Czech",
        "cu": "Church Slavic", "cv": "Chuvash", "cy": "Welsh", "da": "Danish",
        "de": "German", "dv": "Divehi", "dz": "Dzongkha", "ee": "Ewe",
        "el": "Greek", "en": "English", "eo": "Esperanto", "es": "Spanish",
        "et": "Estonian", "eu": "Basque", "fa": "Persian", "ff": "Fulah",
        "fi": "Finnish", "fj": "Fijian", "fo": "Faroese", "fr": "French",
        "fy": "Western Frisian", "ga": "Irish", "gd": "Scottish Gaelic", "gl": "Galician",
        "gn": "Guarani", "gu": "Gujarati", "gv": "Manx", "ha": "Hausa",
        "he": "Hebrew", "hi": "Hindi", "ho": "Hiri Motu", "hr": "Croatian",
        "ht": "Haitian Creole", "hu": "Hungarian", "hy": "Armenian", "hz": "Herero",
        "ia": "Interlingua", "id": "Indonesian", "ie": "Interlingue", "ig": "Igbo",
        "ii": "Sichuan Yi", "ik": "Inupiaq", "io": "Ido", "is": "Icelandic",
        "it": "Italian", "iu": "Inuktitut", "ja": "Japanese", "jv": "Javanese",
        "ka": "Georgian", "kg": "Kongo", "ki": "Kikuyu", "kj": "Kuanyama",
        "kk": "Kazakh", "kl": "Kalaallisut", "km": "Khmer", "kn": "Kannada",
        "ko": "Korean", "kr": "Kanuri", "ks": "Kashmiri", "ku": "Kurdish",
        "kv": "Komi", "kw": "Cornish", "ky": "Kyrgyz", "la": "Latin",
        "lb": "Luxembourgish", "lg": "Ganda", "li": "Limburgish", "ln": "Lingala",
        "lo": "Lao", "lt": "Lithuanian", "lu": "Luba-Katanga", "lv": "Latvian",
        "mg": "Malagasy", "mh": "Marshallese", "mi": "Maori", "mk": "Macedonian",
        "ml": "Malayalam", "mn": "Mongolian", "mr": "Marathi", "ms": "Malay",
        "mt": "Maltese", "my": "Burmese", "na": "Nauru", "nb": "Norwegian Bokmal",
        "nd": "North Ndebele", "ne": "Nepali", "ng": "Ndonga", "nl": "Dutch",
        "nn": "Norwegian Nynorsk", "no": "Norwegian", "nr": "South Ndebele", "nv": "Navajo",
        "ny": "Chichewa", "oc": "Occitan", "oj": "Ojibwa", "om": "Oromo",
        "or": "Oriya", "os": "Ossetian", "pa": "Punjabi", "pi": "Pali",
        "pl": "Polish", "ps": "Pashto", "pt": "Portuguese", "qu": "Quechua",
        "rm": "Romansh", "rn": "Rundi", "ro": "Romanian", "ru": "Russian",
        "rw": "Kinyarwanda", "sa": "Sanskrit", "sc": "Sardinian", "sd": "Sindhi",
        "se": "Northern Sami", "sg": "Sango", "si": "Sinhala", "sk": "Slovak",
        "sl": "Slovenian", "sm": "Samoan", "sn": "Shona", "so": "Somali",
        "sq": "Albanian", "sr": "Serbian", "ss": "Swati", "st": "Southern Sotho",
        "su": "Sundanese", "sv": "Swedish", "sw": "Swahili", "ta": "Tamil",
        "te": "Telugu", "tg": "Tajik", "th": "Thai", "ti": "Tigrinya",
        "tk": "Turkmen", "tl": "Tagalog", "tn": "Tswana", "to": "Tongan",
        "tr": "Turkish", "ts": "Tsonga", "tt": "Tatar", "tw": "Twi",
        "ty": "Tahitian", "ug": "Uyghur", "uk": "Ukrainian", "ur": "Urdu",
        "uz": "Uzbek", "ve": "Venda", "vi": "Vietnamese", "vo": "Volapuk",
        "wa": "Walloon", "wo": "Wolof", "xh": "Xhosa", "yi": "Yiddish",
        "yo": "Yoruba", "za": "Zhuang", "zh": "Chinese", "zu": "Zulu",
    }
    _TRAILING_YEAR_RE = re.compile(r'\s*\((\d{4})\)\s*$')

    # First-(YYYY) detector for v1.15.0+ folder-name cleanup. Some providers ship
    # titles like "Cool Hand Luke 4K (1967) PAUL NEWMAN (1967)" — ChannelsDVR
    # scrapes off the folder name and fails to match those because of the
    # trailing junk. Truncating at the first (YYYY) yields "Cool Hand Luke 4K"
    # which then has quality tokens stripped to give "Cool Hand Luke".
    _FIRST_YEAR_RE = re.compile(r'\((\d{4})\)')

    # Bare trailing year (no parens) at the very end of a title, e.g.
    # "Wicked: For Good - 2025". The negative lookbehind stops it matching the
    # tail of a longer digit run ("12345"). Used by
    # _strip_redundant_trailing_year to de-duplicate the year a provider stuffs
    # into the title against the (YYYY) suffix the plugin adds.
    _BARE_TRAILING_YEAR_RE = re.compile(r'(?<!\d)(\d{4})\s*$')

    # Quality / encoding tokens commonly stuffed into provider VOD titles.
    # Stripped from folder names so media-server scrapers see a clean title.
    # Word-boundary anchored so legitimate substrings ("Whiplash" etc.) survive.
    _QUALITY_TOKEN_ALT = (
        r'4K|4KDV|DV|DoVi|UHD|FHD|HD|SD|HDR(?:10\+?)?|HEVC|H\.?26[45]|x26[45]|'
        r'1080p|720p|2160p|480p|BluRay|BDRip|DVDRip|WEB-?DL|HDTV|REMUX'
    )
    _QUALITY_TOKEN_RE = re.compile(r'\b(' + _QUALITY_TOKEN_ALT + r')\b', re.IGNORECASE)

    # Edge-anchored variants for NFO titles. Folder names can afford to strip
    # these anywhere; a <title> cannot — "NTSF:SD:SUV::" is a real show, and
    # removing its interior "SD" corrupts the name.
    _LEADING_QUALITY_RE = re.compile(
        r'^(?:(?:' + _QUALITY_TOKEN_ALT + r')\b[\s\-_:|]*)+', re.IGNORECASE)
    _TRAILING_QUALITY_RE = re.compile(
        r'(?:[\s\-_:|]*\b(?:' + _QUALITY_TOKEN_ALT + r'))+\s*$', re.IGNORECASE)
    # If removing a trailing quality token leaves the title dangling on a
    # connector, the token was part of the name: "WWII in HD" is a real
    # series, and "WWII in" is not a title anyone meant to write.
    _DANGLING_TAIL_RE = re.compile(
        r'\b(?:a|an|the|in|on|at|of|to|for|and|or|with|from|is|my)$', re.IGNORECASE)

    # Year-bucket category names like "2026 Movies", "1990s Series",
    # "2020 TV Shows" — these are navigation buckets from the IPTV provider's
    # category list, not real genres. Suppressed when the genre would
    # otherwise be one of these.
    _YEAR_BUCKET_GENRE_RE = re.compile(
        r'^\d{2,4}s?\s+(movies?|series|tv\s*shows?)$',
        re.IGNORECASE,
    )

    fields = [
        {
            "id": "sec_setup",
            "label": "Setup",
            "type": "section"
        },
        {
            "id": "dispatcharr_url",
            "label": "Dispatcharr URL",
            "type": "string",
            "default": "",
            "placeholder": "http://192.168.1.10:9191",
            "help_text": "Written into every .strm file. Use an address your media server can reach, not localhost.",
            "section": "sec_setup"
        },
        {
            "id": "root_folder",
            "label": "Movies folder",
            "type": "string",
            "default": "/VODS/Movies",
            "help_text": "Where movie folders are written, as a path inside the Dispatcharr container.",
            "section": "sec_setup"
        },
        {
            "id": "series_root_folder",
            "label": "Series folder",
            "type": "string",
            "default": "/VODS/Series",
            "help_text": "Where series folders are written, as a path inside the Dispatcharr container.",
            "section": "sec_setup"
        },
        {
            "id": "sec_movies",
            "label": "Movies",
            "type": "section"
        },
        {
            "id": "batch_size",
            "label": "Movies per run",
            "type": "select",
            "default": "250",
            "options": [
                {
                    "value": "10",
                    "label": "10"
                },
                {
                    "value": "100",
                    "label": "100"
                },
                {
                    "value": "200",
                    "label": "200"
                },
                {
                    "value": "500",
                    "label": "500"
                },
                {
                    "value": "1000",
                    "label": "1,000"
                },
                {
                    "value": "all",
                    "label": "All"
                }
            ],
            "help_text": "How many new movies Generate movies writes each time. Already-written movies are skipped.",
            "section": "sec_movies"
        },
        {
            "id": "generate_nfo",
            "label": "Write movie NFO files",
            "type": "boolean",
            "default": True,
            "help_text": "Title, year, genres, plot, rating, IDs and poster, for your media server to read.",
            "section": "sec_movies"
        },
        {
            "id": "nest_movies_by_category",
            "label": "Group movies by category",
            "type": "boolean",
            "default": False,
            "help_text": "Put each movie in a subfolder named after its provider category.",
            "section": "sec_movies"
        },
        {
            "id": "dedupe_movies_across_categories",
            "label": "One copy per movie",
            "type": "boolean",
            "default": False,
            "help_text": "When grouping by category, put a movie that's in several categories in the first one only.",
            "section": "sec_movies"
        },
        {
            "id": "nest_movies_by_language",
            "label": "Group movies by language",
            "type": "boolean",
            "default": False,
            "help_text": "Put each movie in a subfolder for the language in its title, such as Spanish.",
            "section": "sec_movies"
        },
        {
            "id": "min_movie_year",
            "label": "Skip movies older than",
            "type": "number",
            "default": 0,
            "min": 0,
            "max": 2100,
            "step": 1,
            "help_text": "A year, such as 2000. 0 keeps every year. Movies with no year are kept.",
            "section": "sec_movies"
        },
        {
            "id": "sec_series",
            "label": "Series",
            "type": "section"
        },
        {
            "id": "series_batch_size",
            "label": "Series per run",
            "type": "select",
            "default": "10",
            "options": [
                {
                    "value": "10",
                    "label": "10"
                },
                {
                    "value": "50",
                    "label": "50"
                },
                {
                    "value": "100",
                    "label": "100"
                },
                {
                    "value": "200",
                    "label": "200"
                },
                {
                    "value": "500",
                    "label": "500"
                },
                {
                    "value": "all",
                    "label": "All"
                }
            ],
            "help_text": "How many series Generate series processes each time. Series are slower than movies.",
            "section": "sec_series"
        },
        {
            "id": "generate_series_nfo",
            "label": "Write series NFO files",
            "type": "boolean",
            "default": True,
            "help_text": "A tvshow.nfo per series and an NFO per episode.",
            "section": "sec_series"
        },
        {
            "id": "refresh_existing",
            "label": "Check existing series for new episodes",
            "type": "boolean",
            "default": False,
            "help_text": "Turn on for the nightly rescan, so series you already have get new episodes.",
            "section": "sec_series"
        },
        {
            "id": "nest_series_by_category",
            "label": "Group series by category",
            "type": "boolean",
            "default": False,
            "help_text": "Put each series in a subfolder named after its provider category.",
            "section": "sec_series"
        },
        {
            "id": "dedupe_series_across_categories",
            "label": "One copy per series",
            "type": "boolean",
            "default": False,
            "help_text": "When grouping by category, put a series that's in several categories in the first one only.",
            "section": "sec_series"
        },
        {
            "id": "nest_series_by_language",
            "label": "Group series by language",
            "type": "boolean",
            "default": False,
            "help_text": "Put each series in a subfolder for the language in its title, such as Spanish.",
            "section": "sec_series"
        },
        {
            "id": "min_series_year",
            "label": "Skip series older than",
            "type": "number",
            "default": 0,
            "min": 0,
            "max": 2100,
            "step": 1,
            "help_text": "A year, such as 2015, by the year the series started. 0 keeps every year. Series with no year are kept.",
            "section": "sec_series"
        },
        {
            "id": "sec_schedule",
            "label": "Nightly rescan",
            "type": "section"
        },
        {
            "id": "schedule_when",
            "label": "When",
            "type": "select",
            "default": "0 3 * * *",
            "options": [
                {
                    "value": "0 3 * * *",
                    "label": "Every day at 3:00"
                },
                {
                    "value": "0 5 * * *",
                    "label": "Every day at 5:00"
                },
                {
                    "value": "0 */12 * * *",
                    "label": "Every 12 hours"
                },
                {
                    "value": "0 */6 * * *",
                    "label": "Every 6 hours"
                },
                {
                    "value": "0 3 * * 0",
                    "label": "Every Sunday at 3:00"
                },
                {
                    "value": "custom",
                    "label": "Custom (cron below)"
                }
            ],
            "help_text": "Click Save schedule after changing.",
            "section": "sec_schedule"
        },
        {
            "id": "schedule_cron",
            "label": "Custom schedule (cron)",
            "type": "string",
            "default": "0 3 * * *",
            "placeholder": "0 3 * * *",
            "help_text": "Used when When is Custom: minute, hour, day of month, month, day of week.",
            "section": "sec_schedule"
        },
        {
            "id": "schedule_timezone",
            "label": "Timezone",
            "type": "select",
            "default": "UTC",
            "options": [
                {
                    "value": "UTC",
                    "label": "UTC"
                },
                {
                    "value": "America/New_York",
                    "label": "US Eastern - New York"
                },
                {
                    "value": "America/Chicago",
                    "label": "US Central - Chicago"
                },
                {
                    "value": "America/Denver",
                    "label": "US Mountain - Denver"
                },
                {
                    "value": "America/Phoenix",
                    "label": "US Mountain, no DST - Phoenix"
                },
                {
                    "value": "America/Los_Angeles",
                    "label": "US Pacific - Los Angeles"
                },
                {
                    "value": "America/Anchorage",
                    "label": "US Alaska - Anchorage"
                },
                {
                    "value": "Pacific/Honolulu",
                    "label": "US Hawaii - Honolulu"
                },
                {
                    "value": "America/Toronto",
                    "label": "Canada Eastern - Toronto"
                },
                {
                    "value": "America/Vancouver",
                    "label": "Canada Pacific - Vancouver"
                },
                {
                    "value": "America/Halifax",
                    "label": "Canada Atlantic - Halifax"
                },
                {
                    "value": "America/Mexico_City",
                    "label": "Mexico City"
                },
                {
                    "value": "America/Bogota",
                    "label": "Colombia - Bogota"
                },
                {
                    "value": "America/Lima",
                    "label": "Peru - Lima"
                },
                {
                    "value": "America/Santiago",
                    "label": "Chile - Santiago"
                },
                {
                    "value": "America/Sao_Paulo",
                    "label": "Brazil - Sao Paulo"
                },
                {
                    "value": "America/Argentina/Buenos_Aires",
                    "label": "Argentina - Buenos Aires"
                },
                {
                    "value": "Europe/London",
                    "label": "UK - London"
                },
                {
                    "value": "Europe/Dublin",
                    "label": "Ireland - Dublin"
                },
                {
                    "value": "Europe/Lisbon",
                    "label": "Portugal - Lisbon"
                },
                {
                    "value": "Europe/Madrid",
                    "label": "Spain - Madrid"
                },
                {
                    "value": "Europe/Paris",
                    "label": "France - Paris"
                },
                {
                    "value": "Europe/Berlin",
                    "label": "Germany - Berlin"
                },
                {
                    "value": "Europe/Amsterdam",
                    "label": "Netherlands - Amsterdam"
                },
                {
                    "value": "Europe/Rome",
                    "label": "Italy - Rome"
                },
                {
                    "value": "Europe/Zurich",
                    "label": "Switzerland - Zurich"
                },
                {
                    "value": "Europe/Stockholm",
                    "label": "Sweden - Stockholm"
                },
                {
                    "value": "Europe/Athens",
                    "label": "Greece - Athens"
                },
                {
                    "value": "Europe/Helsinki",
                    "label": "Finland - Helsinki"
                },
                {
                    "value": "Europe/Warsaw",
                    "label": "Poland - Warsaw"
                },
                {
                    "value": "Europe/Bucharest",
                    "label": "Romania - Bucharest"
                },
                {
                    "value": "Europe/Istanbul",
                    "label": "Turkey - Istanbul"
                },
                {
                    "value": "Europe/Moscow",
                    "label": "Russia - Moscow"
                },
                {
                    "value": "Africa/Cairo",
                    "label": "Egypt - Cairo"
                },
                {
                    "value": "Africa/Johannesburg",
                    "label": "South Africa - Johannesburg"
                },
                {
                    "value": "Africa/Lagos",
                    "label": "Nigeria - Lagos"
                },
                {
                    "value": "Africa/Nairobi",
                    "label": "Kenya - Nairobi"
                },
                {
                    "value": "Asia/Jerusalem",
                    "label": "Israel - Jerusalem"
                },
                {
                    "value": "Asia/Dubai",
                    "label": "UAE - Dubai"
                },
                {
                    "value": "Asia/Riyadh",
                    "label": "Saudi Arabia - Riyadh"
                },
                {
                    "value": "Asia/Tehran",
                    "label": "Iran - Tehran"
                },
                {
                    "value": "Asia/Karachi",
                    "label": "Pakistan - Karachi"
                },
                {
                    "value": "Asia/Kolkata",
                    "label": "India - Kolkata"
                },
                {
                    "value": "Asia/Dhaka",
                    "label": "Bangladesh - Dhaka"
                },
                {
                    "value": "Asia/Bangkok",
                    "label": "Thailand - Bangkok"
                },
                {
                    "value": "Asia/Jakarta",
                    "label": "Indonesia - Jakarta"
                },
                {
                    "value": "Asia/Singapore",
                    "label": "Singapore"
                },
                {
                    "value": "Asia/Hong_Kong",
                    "label": "Hong Kong"
                },
                {
                    "value": "Asia/Shanghai",
                    "label": "China - Shanghai"
                },
                {
                    "value": "Asia/Tokyo",
                    "label": "Japan - Tokyo"
                },
                {
                    "value": "Asia/Seoul",
                    "label": "South Korea - Seoul"
                },
                {
                    "value": "Asia/Manila",
                    "label": "Philippines - Manila"
                },
                {
                    "value": "Australia/Perth",
                    "label": "Australia Western - Perth"
                },
                {
                    "value": "Australia/Adelaide",
                    "label": "Australia Central - Adelaide"
                },
                {
                    "value": "Australia/Brisbane",
                    "label": "Australia Eastern, no DST - Brisbane"
                },
                {
                    "value": "Australia/Sydney",
                    "label": "Australia Eastern - Sydney"
                },
                {
                    "value": "Pacific/Auckland",
                    "label": "New Zealand - Auckland"
                }
            ],
            "help_text": "The timezone the schedule runs in.",
            "section": "sec_schedule"
        },
        {
            "id": "schedule_target",
            "label": "What to run",
            "type": "select",
            "default": "rescan_all",
            "options": [
                {
                    "value": "rescan_all",
                    "label": "Full rescan (movies and series)"
                },
                {
                    "value": "generate_movies",
                    "label": "Movies only"
                },
                {
                    "value": "generate_series",
                    "label": "Series only"
                },
                {
                    "value": "scan_all_vods",
                    "label": "Catalogue snapshot only"
                }
            ],
            "section": "sec_schedule"
        },
        {
            "id": "sec_filters",
            "label": "Filters",
            "type": "section",
            "collapsed": True
        },
        {
            "id": "providers",
            "label": "Only these providers",
            "type": "multiselect",
            "default": [],
            "options": [],
            "placeholder": "All providers",
            "help_text": "Leave empty for all. A new provider shows here after you run Catalogue snapshot.",
            "section": "sec_filters"
        },
        {
            "id": "categories_include",
            "label": "Only these categories",
            "type": "multiselect",
            "default": [],
            "options": [],
            "placeholder": "All categories",
            "help_text": "Leave empty for all. The list comes from Catalogue snapshot.",
            "section": "sec_filters"
        },
        {
            "id": "categories_exclude",
            "label": "Skip these categories",
            "type": "multiselect",
            "default": [],
            "options": [],
            "placeholder": "None",
            "help_text": "Titles with no category are never skipped.",
            "section": "sec_filters"
        },
        {
            "id": "language_sync",
            "label": "Only these languages",
            "type": "multiselect",
            "default": [],
            "options": [
                {
                    "value": "sq",
                    "label": "Albanian (sq)"
                },
                {
                    "value": "ar",
                    "label": "Arabic (ar)"
                },
                {
                    "value": "bn",
                    "label": "Bengali (bn)"
                },
                {
                    "value": "bg",
                    "label": "Bulgarian (bg)"
                },
                {
                    "value": "zh",
                    "label": "Chinese (zh)"
                },
                {
                    "value": "hr",
                    "label": "Croatian (hr)"
                },
                {
                    "value": "cs",
                    "label": "Czech (cs)"
                },
                {
                    "value": "da",
                    "label": "Danish (da)"
                },
                {
                    "value": "nl",
                    "label": "Dutch (nl)"
                },
                {
                    "value": "en",
                    "label": "English (en)"
                },
                {
                    "value": "fi",
                    "label": "Finnish (fi)"
                },
                {
                    "value": "fr",
                    "label": "French (fr)"
                },
                {
                    "value": "de",
                    "label": "German (de)"
                },
                {
                    "value": "el",
                    "label": "Greek (el)"
                },
                {
                    "value": "he",
                    "label": "Hebrew (he)"
                },
                {
                    "value": "hi",
                    "label": "Hindi (hi)"
                },
                {
                    "value": "hu",
                    "label": "Hungarian (hu)"
                },
                {
                    "value": "id",
                    "label": "Indonesian (id)"
                },
                {
                    "value": "it",
                    "label": "Italian (it)"
                },
                {
                    "value": "ja",
                    "label": "Japanese (ja)"
                },
                {
                    "value": "ko",
                    "label": "Korean (ko)"
                },
                {
                    "value": "ml",
                    "label": "Malayalam (ml)"
                },
                {
                    "value": "no",
                    "label": "Norwegian (no)"
                },
                {
                    "value": "fa",
                    "label": "Persian (fa)"
                },
                {
                    "value": "pl",
                    "label": "Polish (pl)"
                },
                {
                    "value": "pt",
                    "label": "Portuguese (pt)"
                },
                {
                    "value": "pa",
                    "label": "Punjabi (pa)"
                },
                {
                    "value": "ro",
                    "label": "Romanian (ro)"
                },
                {
                    "value": "ru",
                    "label": "Russian (ru)"
                },
                {
                    "value": "sr",
                    "label": "Serbian (sr)"
                },
                {
                    "value": "sk",
                    "label": "Slovak (sk)"
                },
                {
                    "value": "es",
                    "label": "Spanish (es)"
                },
                {
                    "value": "sv",
                    "label": "Swedish (sv)"
                },
                {
                    "value": "tl",
                    "label": "Tagalog (tl)"
                },
                {
                    "value": "ta",
                    "label": "Tamil (ta)"
                },
                {
                    "value": "te",
                    "label": "Telugu (te)"
                },
                {
                    "value": "th",
                    "label": "Thai (th)"
                },
                {
                    "value": "tr",
                    "label": "Turkish (tr)"
                },
                {
                    "value": "uk",
                    "label": "Ukrainian (uk)"
                },
                {
                    "value": "ur",
                    "label": "Urdu (ur)"
                },
                {
                    "value": "vi",
                    "label": "Vietnamese (vi)"
                }
            ],
            "placeholder": "All languages",
            "help_text": "Only titles in these languages, read from the start of the title (ES - Title) or else from the category. Leave empty for all.",
            "section": "sec_filters"
        },
        {
            "id": "language_untagged",
            "label": "Titles with no language",
            "type": "select",
            "default": "skip",
            "options": [
                {
                    "value": "skip",
                    "label": "Skip them"
                },
                {
                    "value": "keep",
                    "label": "Keep them"
                }
            ],
            "help_text": "When Only these languages is set: what to do with titles whose language isn't in the title or category.",
            "section": "sec_filters"
        },
        {
            "id": "sec_naming",
            "label": "Folder and file names",
            "type": "section",
            "collapsed": True
        },
        {
            "id": "strip_provider_tags",
            "label": "Remove provider tags",
            "type": "boolean",
            "default": False,
            "help_text": "Removes tags like -TOP -, 4K-TOP -, -D+ - and SHWT - from names. Renames affected folders.",
            "section": "sec_naming"
        },
        {
            "id": "title_strip_prefixes",
            "label": "Also remove",
            "type": "text",
            "default": "",
            "rows": 2,
            "placeholder": "VIP\nre:\\s*\\[MULTI\\]$",
            "help_text": "Your own tags, one per line or comma-separated. Start a line with re: for a regular expression.",
            "section": "sec_naming"
        },
        {
            "id": "name_from_tmdb",
            "label": "Use TMDB names",
            "type": "boolean",
            "default": False,
            "help_text": "Name folders and files from TMDB's title and year when a title has a TMDB ID. Needs a TMDB key.",
            "section": "sec_naming"
        },
        {
            "id": "tmdb_api_key",
            "label": "TMDB API key",
            "type": "string",
            "default": "",
            "input_type": "password",
            "help_text": "Free from themoviedb.org → Settings → API. The v3 key or the read access token both work.",
            "section": "sec_naming"
        },
        {
            "id": "tmdb_language",
            "label": "TMDB name language",
            "type": "select",
            "default": "en-US",
            "options": [
                {
                    "value": "ar-SA",
                    "label": "Arabic"
                },
                {
                    "value": "zh-CN",
                    "label": "Chinese (simplified)"
                },
                {
                    "value": "zh-TW",
                    "label": "Chinese (traditional)"
                },
                {
                    "value": "cs-CZ",
                    "label": "Czech"
                },
                {
                    "value": "da-DK",
                    "label": "Danish"
                },
                {
                    "value": "nl-NL",
                    "label": "Dutch"
                },
                {
                    "value": "en-US",
                    "label": "English (US)"
                },
                {
                    "value": "en-GB",
                    "label": "English (UK)"
                },
                {
                    "value": "fi-FI",
                    "label": "Finnish"
                },
                {
                    "value": "fr-FR",
                    "label": "French"
                },
                {
                    "value": "fr-CA",
                    "label": "French (Canada)"
                },
                {
                    "value": "de-DE",
                    "label": "German"
                },
                {
                    "value": "el-GR",
                    "label": "Greek"
                },
                {
                    "value": "he-IL",
                    "label": "Hebrew"
                },
                {
                    "value": "hi-IN",
                    "label": "Hindi"
                },
                {
                    "value": "hu-HU",
                    "label": "Hungarian"
                },
                {
                    "value": "id-ID",
                    "label": "Indonesian"
                },
                {
                    "value": "it-IT",
                    "label": "Italian"
                },
                {
                    "value": "ja-JP",
                    "label": "Japanese"
                },
                {
                    "value": "ko-KR",
                    "label": "Korean"
                },
                {
                    "value": "no-NO",
                    "label": "Norwegian"
                },
                {
                    "value": "fa-IR",
                    "label": "Persian"
                },
                {
                    "value": "pl-PL",
                    "label": "Polish"
                },
                {
                    "value": "pt-BR",
                    "label": "Portuguese (Brazil)"
                },
                {
                    "value": "pt-PT",
                    "label": "Portuguese (Portugal)"
                },
                {
                    "value": "ro-RO",
                    "label": "Romanian"
                },
                {
                    "value": "ru-RU",
                    "label": "Russian"
                },
                {
                    "value": "sr-RS",
                    "label": "Serbian"
                },
                {
                    "value": "es-ES",
                    "label": "Spanish (Spain)"
                },
                {
                    "value": "es-MX",
                    "label": "Spanish (Latin America)"
                },
                {
                    "value": "sv-SE",
                    "label": "Swedish"
                },
                {
                    "value": "th-TH",
                    "label": "Thai"
                },
                {
                    "value": "tr-TR",
                    "label": "Turkish"
                },
                {
                    "value": "uk-UA",
                    "label": "Ukrainian"
                },
                {
                    "value": "vi-VN",
                    "label": "Vietnamese"
                }
            ],
            "section": "sec_naming"
        },
        {
            "id": "append_tmdb_id_to_folder",
            "label": "Add TMDB ID to folder names",
            "type": "boolean",
            "default": False,
            "help_text": "Adds a tag such as {tmdb-378} so your media server matches the exact title. Renames folders.",
            "section": "sec_naming"
        },
        {
            "id": "tmdb_tag_format",
            "label": "TMDB ID format",
            "type": "select",
            "default": "plex",
            "options": [
                {
                    "value": "plex",
                    "label": "{tmdb-123} for Plex and Channels DVR"
                },
                {
                    "value": "jellyfin",
                    "label": "[tmdbid-123] for Jellyfin and Emby"
                }
            ],
            "section": "sec_naming"
        },
        {
            "id": "language_filename_suffix",
            "label": "Add language to names",
            "type": "boolean",
            "default": False,
            "help_text": "Adds - [Spanish] and so on, so two languages of the same title don't overwrite each other.",
            "section": "sec_naming"
        },
        {
            "id": "sec_nfo",
            "label": "NFO files",
            "type": "section",
            "collapsed": True
        },
        {
            "id": "title_tag",
            "label": "Tag titles with",
            "type": "string",
            "default": "",
            "placeholder": "[VOD]",
            "help_text": "Text added to every movie and series title, such as [VOD], so streamed titles stand out. Use Rewrite NFO files to update existing ones.",
            "section": "sec_nfo"
        },
        {
            "id": "title_tag_position",
            "label": "Tag position",
            "type": "select",
            "default": "suffix",
            "options": [
                {
                    "value": "suffix",
                    "label": "After the title: The Matrix [VOD]"
                },
                {
                    "value": "prefix",
                    "label": "Before the title: [VOD] The Matrix"
                }
            ],
            "section": "sec_nfo"
        },
        {
            "id": "nfo_omit_title",
            "label": "Leave out titles",
            "type": "boolean",
            "default": False,
            "help_text": "Let Jellyfin and Emby take titles from TMDB instead of the NFO.",
            "section": "sec_nfo"
        },
        {
            "id": "nfo_write_language",
            "label": "Write the title's language",
            "type": "boolean",
            "default": False,
            "help_text": "Adds a <language> tag from the title prefix, so Jellyfin fetches TMDB text in that language.",
            "section": "sec_nfo"
        },
        {
            "id": "sec_sync",
            "label": "Library sync",
            "type": "section",
            "collapsed": True
        },
        {
            "id": "prune_removed",
            "label": "Remove titles the provider dropped",
            "type": "boolean",
            "default": False,
            "help_text": "After a full run with batch sizes set to All, delete files for titles no longer in the catalogue. Won't delete more than half a library at once.",
            "section": "sec_sync"
        },
        {
            "id": "external_movie_libraries",
            "label": "Movies you already have",
            "type": "text",
            "default": "",
            "rows": 2,
            "placeholder": "/media/movies",
            "help_text": "Paths to your own movie libraries inside the container, one per line. Those titles are skipped. Nothing there is changed.",
            "section": "sec_sync"
        },
        {
            "id": "external_series_libraries",
            "label": "Series you already have",
            "type": "text",
            "default": "",
            "rows": 2,
            "placeholder": "/media/tv",
            "help_text": "Paths to your own TV libraries inside the container, one per line.",
            "section": "sec_sync"
        },
        {
            "id": "sec_after",
            "label": "After each run",
            "type": "section",
            "collapsed": True
        },
        {
            "id": "media_server_type",
            "label": "Tell your media server",
            "type": "select",
            "default": "off",
            "options": [
                {
                    "value": "off",
                    "label": "Off"
                },
                {
                    "value": "jellyfin",
                    "label": "Jellyfin"
                },
                {
                    "value": "emby",
                    "label": "Emby"
                },
                {
                    "value": "channels",
                    "label": "Channels DVR"
                },
                {
                    "value": "kodi",
                    "label": "Kodi"
                }
            ],
            "help_text": "Asks it to rescan its libraries when a run added, removed or rewrote titles, so changes show up right away.",
            "section": "sec_after"
        },
        {
            "id": "media_server_url",
            "label": "Media server address",
            "type": "string",
            "default": "",
            "placeholder": "http://192.168.1.10:8096",
            "help_text": "As Dispatcharr reaches it. Usual ports: Jellyfin and Emby 8096, Channels DVR 8089, Kodi 8080.",
            "section": "sec_after"
        },
        {
            "id": "media_server_token",
            "label": "Media server key",
            "type": "string",
            "default": "",
            "input_type": "password",
            "help_text": "Jellyfin or Emby API key (Dashboard → API Keys), or user:password for Kodi. Channels DVR needs none.",
            "section": "sec_after"
        },
        {
            "id": "discord_webhook_url",
            "label": "Discord webhook URL",
            "type": "string",
            "default": "",
            "input_type": "password",
            "placeholder": "https://discord.com/api/webhooks/…",
            "help_text": "Posts a summary of each run to this Discord channel. Leave empty for none.",
            "section": "sec_after"
        },
        {
            "id": "discord_post_mode",
            "label": "Discord posts",
            "type": "select",
            "default": "changes",
            "options": [
                {
                    "value": "changes",
                    "label": "When something changed or went wrong"
                },
                {
                    "value": "every",
                    "label": "Every run"
                },
                {
                    "value": "errors",
                    "label": "Only when something went wrong"
                }
            ],
            "section": "sec_after"
        },
        {
            "id": "sec_advanced",
            "label": "Advanced",
            "type": "section",
            "collapsed": True
        },
        {
            "id": "omit_stream_id",
            "label": "Let Dispatcharr pick the stream",
            "type": "boolean",
            "default": False,
            "help_text": "Leaves the stream ID out of links so Dispatcharr can fail over between providers. Needs a Dispatcharr build with VOD failover.",
            "section": "sec_advanced"
        },
        {
            "id": "category_filter",
            "label": "Only categories starting with",
            "type": "string",
            "default": "",
            "placeholder": "[EN], [FR]",
            "help_text": "Comma-separated beginnings of category names, such as [EN], [FR]. Works with the dropdowns under Filters.",
            "section": "sec_advanced"
        },
        {
            "id": "category_exclude",
            "label": "Skip categories starting with",
            "type": "string",
            "default": "",
            "placeholder": "FOR ADULTS, XXX",
            "help_text": "Comma-separated beginnings of category names to leave out, such as FOR ADULTS, XXX.",
            "section": "sec_advanced"
        }
    ]

    actions = [
        {
            "id": "generate_movies",
            "label": "Generate movies",
            "description": "Writes the next batch of movies. Movies already on disk are skipped.",
            "button_label": "Generate",
            "button_variant": "filled",
            "button_color": "green",
            "async": True
        },
        {
            "id": "generate_series",
            "label": "Generate series",
            "description": "Writes the next batch of series and their episodes.",
            "button_label": "Generate",
            "button_variant": "filled",
            "button_color": "green",
            "async": True
        },
        {
            "id": "rescan_all",
            "label": "Full rescan",
            "description": "Movies and series, refreshing every existing link. This is what the nightly rescan runs.",
            "button_label": "Rescan",
            "button_variant": "filled",
            "button_color": "teal",
            "async": True,
            "confirm": {
                "required": True,
                "title": "Run a full rescan now?",
                "message": "Goes through every movie and series. On a large catalogue this takes a while; progress shows here."
            }
        },
        {
            "id": "scan_all_vods",
            "label": "Catalogue snapshot",
            "description": "Counts movies and series per provider, lists category names and refreshes the provider list. Read-only.",
            "button_label": "Scan",
            "button_variant": "light",
            "button_color": "blue"
        },
        {
            "id": "apply_schedule",
            "label": "Save schedule",
            "description": "Turns the nightly rescan on, or updates it. Click again after changing any setting.",
            "button_label": "Save",
            "button_variant": "light",
            "button_color": "blue"
        },
        {
            "id": "schedule_status",
            "label": "Schedule status",
            "description": "Shows the schedule, its last run and whether settings changed since it was saved.",
            "button_label": "Status",
            "button_variant": "light",
            "button_color": "blue"
        },
        {
            "id": "schedule_test_fire",
            "label": "Run the scheduled job now",
            "description": "Runs what the schedule runs, right now, to check it works.",
            "button_label": "Run",
            "button_variant": "light",
            "button_color": "blue",
            "confirm": {
                "required": True,
                "title": "Run the scheduled job now?",
                "message": "Runs the scheduled action with the saved schedule settings. It can take a while."
            }
        },
        {
            "id": "remove_schedule",
            "label": "Turn off schedule",
            "description": "Stops the nightly rescan. Save schedule turns it back on.",
            "button_label": "Turn off",
            "button_variant": "light",
            "button_color": "orange",
            "confirm": {
                "required": True,
                "title": "Turn off the nightly rescan?",
                "message": "You can turn it back on any time with Save schedule."
            }
        },
        {
            "id": "rewrite_nfos",
            "label": "Rewrite NFO files",
            "description": "A full rescan that also updates NFO files to match current settings.",
            "button_label": "Rewrite",
            "button_variant": "light",
            "button_color": "orange",
            "async": True,
            "confirm": {
                "required": True,
                "title": "Rewrite NFO files?",
                "message": "NFO files that differ from current settings are rewritten, so hand edits to them are lost."
            }
        },
        {
            "id": "scan_external_libraries",
            "label": "Scan your libraries",
            "description": "Re-reads the libraries under Library sync so Generate skips titles you already have. Read-only.",
            "button_label": "Scan",
            "button_variant": "light",
            "button_color": "blue"
        },
        {
            "id": "test_media_server",
            "label": "Test media server",
            "description": "Checks the media server under After each run answers, without starting a scan.",
            "button_label": "Test",
            "button_variant": "light",
            "button_color": "blue"
        },
        {
            "id": "test_discord",
            "label": "Send test Discord message",
            "description": "Posts a test message to the Discord webhook under After each run.",
            "button_label": "Test",
            "button_variant": "light",
            "button_color": "blue"
        },
        {
            "id": "cleanup_movies",
            "label": "Delete generated movies",
            "description": "Deletes every .strm and .nfo this plugin wrote under the Movies folder. Your own files are kept.",
            "button_label": "Delete",
            "button_variant": "filled",
            "button_color": "red",
            "confirm": {
                "required": True,
                "title": "Delete generated movie files?",
                "message": "Every .strm and .nfo this plugin wrote under your Movies folder is deleted. Subtitles, posters and other files you added are kept."
            }
        },
        {
            "id": "cleanup_series",
            "label": "Delete generated series",
            "description": "Deletes every .strm and .nfo this plugin wrote under the Series folder. Your own files are kept.",
            "button_label": "Delete",
            "button_variant": "filled",
            "button_color": "red",
            "confirm": {
                "required": True,
                "title": "Delete generated series files?",
                "message": "Every .strm and .nfo this plugin wrote under your Series folder is deleted. Files you added are kept."
            }
        }
    ]

    def run(self, action: str, params: dict, context: dict):
        """Execute plugin action."""
        logger = context.get("logger")
        settings = context.get("settings", {})
        # Background actions get a progress bar in Dispatcharr; scheduled runs
        # and older Dispatcharr versions don't pass one, and that's fine.
        self._progress_cb = context.get("report_progress")
        self._progress_span = (0, 100)
        
        logger.info("=" * 60)
        logger.info("VOD .strm Generator v%s", self.version)
        logger.info("Action: %s", action)
        logger.info("=" * 60)

        if action in self._NAMING_ACTIONS:
            self._configure_run(settings, logger)
        started = time.monotonic()
        try:
            result = self._dispatch(action, settings, logger)
            if action in self._NAMING_ACTIONS and isinstance(result, dict):
                self._after_run(action, result, settings, logger, time.monotonic() - started)
            return result
        finally:
            if self._tmdb is not None:
                self._tmdb.save()
                if self._tmdb.requests:
                    logger.info("TMDB lookups this run: %d (cached for next time)", self._tmdb.requests)

    # Actions that write names; only these need the naming config (and the
    # TMDB cache) set up.
    _NAMING_ACTIONS = {"generate_movies", "generate_series", "rescan_all", "rewrite_nfos"}

    def _dispatch(self, action, settings, logger):
        if action == "test_media_server":
            return self._test_media_server(settings, logger)
        if action == "test_discord":
            return self._test_discord(settings, logger)
        if action == "rewrite_nfos":
            return self._rescan_all(settings, logger, rewrite_nfo=True)
        if action == "scan_external_libraries":
            return self._scan_external_libraries(settings, logger)
        if action == "scan_all_vods":
            return self._scan_all_vods(settings, logger)
        elif action == "generate_movies":
            return self._generate_movies(settings, logger)
        elif action == "generate_series":
            return self._generate_series(settings, logger)
        elif action == "cleanup_movies":
            return self._cleanup_movies(settings, logger)
        elif action == "cleanup_series":
            return self._cleanup_series(settings, logger)
        elif action == "rescan_all":
            return self._rescan_all(settings, logger)
        elif action == "apply_schedule":
            return self._apply_schedule(settings, logger)
        elif action == "remove_schedule":
            return self._remove_schedule(settings, logger)
        elif action == "schedule_status":
            return self._schedule_status(settings, logger)
        elif action == "schedule_test_fire":
            return self._schedule_test_fire(settings, logger)

        return {"status": "error", "message": f"Unknown action: {action}"}
    
    def _scan_all_vods(self, settings: Dict[str, Any], logger):
        """Scan and show total movies and series available."""
        logger.info("Scanning VODs in Dispatcharr...")
        logger.info("")
        
        try:
            from apps.vod.models import Movie, Series, M3UMovieRelation, M3USeriesRelation
            from django.db.models import Count
        except ImportError as e:
            logger.error("Failed to import models: %s", e)
            return {"status": "error", "message": f"Import error: {e}"}

        try:
            # Counts are filtered to content that has at least one relation on an
            # ACTIVE M3U account — same definition Dispatcharr's own VODs UI and
            # the proxy use. Generate only writes active content, so the scan
            # totals now match what will actually be produced. Orphaned content
            # (no active provider) is surfaced separately so the gap is visible.
            active_movie = (
                Movie.objects
                .filter(m3u_relations__m3u_account__is_active=True)
                .distinct().count()
            )
            active_series = (
                Series.objects
                .filter(m3u_relations__m3u_account__is_active=True)
                .distinct().count()
            )
            total_movie = Movie.objects.count()
            total_series = Series.objects.count()
            orphan_movie = total_movie - active_movie
            orphan_series = total_series - active_series
            movie_relations = M3UMovieRelation.objects.filter(m3u_account__is_active=True).count()
            series_relations = M3USeriesRelation.objects.filter(m3u_account__is_active=True).count()

            logger.info("=" * 60)
            logger.info("MOVIES: %d active  (%d M3U relations)", active_movie, movie_relations)
            if orphan_movie:
                logger.info("        %d orphaned — no active provider (won't generate)", orphan_movie)
            logger.info("SERIES: %d active  (%d M3U relations)", active_series, series_relations)
            if orphan_series:
                logger.info("        %d orphaned — no active provider (won't generate)", orphan_series)
            logger.info("=" * 60)

            # Provider breakdown, so `Only these providers` choices make sense.
            provider_ids = set(self._provider_ids(settings))
            per_account = {}
            for model, idx in ((M3UMovieRelation, 0), (M3USeriesRelation, 1)):
                for row in (model.objects
                            .values("m3u_account_id", "m3u_account__name", "m3u_account__is_active")
                            .annotate(n=Count("id"))):
                    entry = per_account.setdefault(
                        row["m3u_account_id"],
                        [row["m3u_account__name"], row["m3u_account__is_active"], 0, 0])
                    entry[2 + idx] += row["n"]
            if per_account:
                logger.info("")
                logger.info("PROVIDERS (%d) — choose in Filters → Only these providers:", len(per_account))
                for account_id, (name, active, mv, sr) in sorted(per_account.items(), key=lambda kv: str(kv[1][0]).lower()):
                    mark = " " if not provider_ids else ("✓" if account_id in provider_ids else "✗")
                    note = "" if active else "  (inactive — not generated)"
                    logger.info("  %s %-30s %7d movies %7d series%s", mark, name, mv, sr, note)
                logger.info("=" * 60)

            # Languages: how this provider tags them, for Only these languages.
            lang_counts = {}
            for model, title_field in ((M3UMovieRelation, "movie__name"), (M3USeriesRelation, "series__name")):
                rows = (model.objects.filter(m3u_account__is_active=True)
                        .values_list(title_field, "category__name").iterator())
                for title, category in rows:
                    code, where = self._detect_language(title, category)
                    entry = lang_counts.setdefault(code, [0, 0])
                    entry[0 if where == "title" else 1] += 1
            if lang_counts:
                logger.info("")
                logger.info("LANGUAGES — for Filters → Only these languages (found in titles / in categories):")
                for code, (in_title, in_cat) in sorted(
                        ((c, v) for c, v in lang_counts.items() if c), key=lambda kv: -sum(kv[1]))[:25]:
                    logger.info("  %-22s %8d  (%d / %d)", f"{self._language_display_name(code)} ({code})",
                                in_title + in_cat, in_title, in_cat)
                untagged = sum(lang_counts.get(None, [0, 0]))
                if untagged:
                    logger.info("  %-22s %8d", "No language found", untagged)
                logger.info("=" * 60)

            # Category breakdown — the exact names to type into Category Filter
            # / Category Exclude. People guess at names their provider shows in
            # titles rather than the category the DB actually stores (#8), so
            # print them, and mark which ones the current filter matches.
            cat_filter_prefixes = self._parse_category_filter(settings.get("category_filter"))
            cat_exclude_prefixes = self._parse_category_filter(settings.get("category_exclude"))
            cat_include_names = set(self._category_names(settings, "categories_include"))
            cat_exclude_names = set(self._category_names(settings, "categories_exclude"))
            any_cat_filter = bool(cat_filter_prefixes or cat_exclude_prefixes or cat_include_names or cat_exclude_names)
            counts = {}
            for model, idx in ((M3UMovieRelation, 0), (M3USeriesRelation, 1)):
                for row in (model.objects
                            .filter(m3u_account__is_active=True)
                            .values("category__name")
                            .annotate(n=Count("id"))):
                    entry = counts.setdefault(row["category__name"], [0, 0])
                    entry[idx] += row["n"]

            if counts:
                logger.info("")
                logger.info("CATEGORIES (%d) — choose in Filters → Only these / Skip these categories:", len(counts))
                if any_cat_filter:
                    logger.info("  ✓ = generated   ✗ = left out by your category filters")
                ordered = sorted(counts.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))
                shown = 0
                matched = 0
                for name, (mv, sr) in ordered:
                    included = self._category_passes(
                        name, cat_filter_prefixes, cat_exclude_prefixes, cat_include_names, cat_exclude_names)
                    if included:
                        matched += 1
                    if shown < self.SCAN_CATEGORY_LIMIT:
                        mark = " " if not any_cat_filter else ("✓" if included else "✗")
                        logger.info("  %s %6d  %r", mark, mv + sr, name if name else "(no category)")
                        shown += 1
                if len(ordered) > shown:
                    logger.info("     ... and %d more", len(ordered) - shown)
                if any_cat_filter:
                    logger.info("")
                    logger.info("  → %d of %d categories will generate.", matched, len(ordered))
                    if matched == 0:
                        logger.warning("  ⚠ NOTHING matches — Generate will produce no files.")
                        logger.warning("    Your filter %s doesn't match any category name above.", cat_filter_prefixes)
                        logger.warning("    Note the filter matches the CATEGORY name, not the movie title.")
                logger.info("=" * 60)

            logger.info("")
            logger.info("Use 'Generate Movie .strm Files' for movies")
            logger.info("Use 'Generate Series .strm Files' for series")

            message = f"Found {active_movie} movies and {active_series} series"
            if orphan_movie or orphan_series:
                message += f" ({orphan_movie + orphan_series} orphaned — no active provider)"

            Plugin._list_cache.clear()
            return {
                "status": "ok",
                "message": message,
                # Rebuild the settings so `Only these providers` lists any
                # provider added since the plugin was last loaded.
                "_dispatcharr": {"refresh": "plugin"},
                "movies": active_movie,
                "series": active_series,
                "movies_orphaned": orphan_movie,
                "series_orphaned": orphan_series,
            }
        except Exception as e:
            logger.error("Scan failed: %s", e)
            return {"status": "error", "message": f"Scan error: {e}"}
    
    # ---- After each run: media server rescan, Discord summary -------------

    HTTP_TIMEOUT = 10
    USER_AGENT = "VOD2MLIB (+https://github.com/write-erase/VOD2MLIB)"
    MEDIA_SERVER_NAMES = {"jellyfin": "Jellyfin", "emby": "Emby", "channels": "Channels DVR", "kodi": "Kodi"}

    def _http(self, method, url, headers=None, body=None):
        """(HTTP status, response text). Network errors raise."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = {"User-Agent": self.USER_AGENT, **(headers or {})}
        if data is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.HTTP_TIMEOUT) as resp:
                return resp.status, resp.read(65536).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, ""

    def _media_server_request(self, settings, purpose):
        """(server name, method, url, headers, body) to test ("test") or
        rescan ("scan") the configured media server; None when it's off."""
        kind = (settings.get("media_server_type") or "off").strip().lower()
        if kind not in self.MEDIA_SERVER_NAMES:
            return None
        base = (settings.get("media_server_url") or "").strip().rstrip("/")
        if base and "://" not in base:
            base = "http://" + base
        token = (settings.get("media_server_token") or "").strip()
        name = self.MEDIA_SERVER_NAMES[kind]
        headers, body = {}, None
        if kind == "jellyfin":
            headers = {"Authorization": f'MediaBrowser Token="{token}"', "X-Emby-Token": token}
            method, path = ("GET", "/System/Info") if purpose == "test" else ("POST", "/Library/Refresh")
        elif kind == "emby":
            headers = {"X-Emby-Token": token}
            method, path = ("GET", "/emby/System/Info") if purpose == "test" else ("POST", "/emby/Library/Refresh")
        elif kind == "channels":
            method, path = ("GET", "/dvr") if purpose == "test" else ("PUT", "/dvr/scanner/scan")
        else:  # kodi
            if token:
                import base64
                headers = {"Authorization": "Basic " + base64.b64encode(token.encode("utf-8")).decode("ascii")}
            method, path = "POST", "/jsonrpc"
            body = {"jsonrpc": "2.0", "id": 1,
                    "method": "JSONRPC.Ping" if purpose == "test" else "VideoLibrary.Scan"}
        return name, method, (base + path) if base else "", headers, body

    def _call_media_server(self, settings, purpose):
        """(ok, message) for a test or rescan request; (None, msg) when off."""
        req = self._media_server_request(settings, purpose)
        if req is None:
            return None, "No media server is set under After each run."
        name, method, url, headers, body = req
        if not url:
            return False, f"{name}: the media server address is empty."
        try:
            status, _ = self._http(method, url, headers, body)
        except Exception as e:
            return False, f"{name} didn't answer at {self._mask_url(url)}: {e}"
        if status in (401, 403):
            return False, f"{name} refused the key (HTTP {status}). Check Media server key."
        if not 200 <= status < 300:
            return False, f"{name} answered HTTP {status} at {self._mask_url(url)}."
        verb = "answered" if purpose == "test" else "is rescanning its libraries"
        return True, f"{name} {verb}."

    def _test_media_server(self, settings, logger):
        ok, message = self._call_media_server(settings, "test")
        (logger.info if ok else logger.warning)(message)
        return {"status": "ok" if ok else "error", "message": message}

    def _run_totals(self, action, result):
        """Counts from a generate/rescan result, for the summary."""
        if action == "generate_movies":
            movies, series = result, {}
        elif action == "generate_series":
            movies, series = {}, result
        else:
            movies = result.get("movies") if isinstance(result.get("movies"), dict) else {}
            series = result.get("series") if isinstance(result.get("series"), dict) else {}

        def removed(r):
            pruned = r.get("pruned") if isinstance(r.get("pruned"), dict) else {}
            return pruned.get("strm", 0) + r.get("external_removed", 0)

        return {
            "movies_added": movies.get("created_strm", 0),
            "episodes_added": series.get("episodes_created", 0),
            "series_with_new": series.get("series_processed", 0),
            "removed": removed(movies) + removed(series),
            "nfo_rewritten": movies.get("rewritten_nfo", 0) + series.get("nfo_rewritten", 0),
            "errors": movies.get("errors", 0) + series.get("errors", 0),
            "failed": result.get("status") != "ok",
        }

    def _after_run(self, action, result, settings, logger, seconds):
        """Rescan the media server and post to Discord, as configured. Never
        raises: a problem here is logged, and the run's result stands."""
        try:
            totals = self._run_totals(action, result)
            changed = bool(totals["movies_added"] or totals["episodes_added"]
                           or totals["removed"] or totals["nfo_rewritten"])
            scan_note = None
            if changed and not totals["failed"]:
                ok, scan_note = self._call_media_server(settings, "scan")
                if ok is not None:
                    (logger.info if ok else logger.warning)(scan_note)
                else:
                    scan_note = None
            self._post_run_summary(action, result, totals, changed, scan_note, settings, logger, seconds)
        except Exception as e:
            logger.warning("After-run steps failed: %s", e)

    def _action_label(self, action):
        return next((a["label"] for a in self.actions if a["id"] == action), action)

    def _discord_post(self, settings, payload):
        url = (settings.get("discord_webhook_url") or "").strip()
        if not url:
            return None, "No Discord webhook is set under After each run."
        try:
            status, _ = self._http("POST", url, {}, payload)
        except Exception as e:
            return False, f"Discord didn't answer: {e}"
        if not 200 <= status < 300:
            return False, f"Discord answered HTTP {status}. Check the webhook URL."
        return True, "Posted to Discord."

    def _post_run_summary(self, action, result, totals, changed, scan_note, settings, logger, seconds):
        if not (settings.get("discord_webhook_url") or "").strip():
            return
        mode = (settings.get("discord_post_mode") or "changes").strip().lower()
        problem = totals["failed"] or totals["errors"] > 0
        if mode == "errors" and not problem:
            return
        if mode == "changes" and not (changed or problem):
            return
        color = 0xE74C3C if totals["failed"] else (0xE67E22 if totals["errors"] else 0x2ECC71)
        fields = []
        if action != "generate_series":
            fields.append({"name": "Movies added", "value": f"{totals['movies_added']:,}", "inline": True})
        if action != "generate_movies":
            fields.append({"name": "Episodes added", "value": f"{totals['episodes_added']:,}"
                           + (f" in {totals['series_with_new']:,} series" if totals["series_with_new"] else ""),
                           "inline": True})
        fields.append({"name": "Removed", "value": f"{totals['removed']:,}", "inline": True})
        if totals["nfo_rewritten"]:
            fields.append({"name": "NFO files rewritten", "value": f"{totals['nfo_rewritten']:,}", "inline": True})
        if totals["errors"]:
            fields.append({"name": "Errors", "value": f"{totals['errors']:,}", "inline": True})
        if scan_note:
            fields.append({"name": "Media server", "value": scan_note[:1024], "inline": False})
        minutes, secs = divmod(int(seconds), 60)
        embed = {
            "title": self._action_label(action),
            "description": str(result.get("message") or "")[:4000],
            "color": color,
            "fields": fields,
            "footer": {"text": f"VOD to Media Library v{self.version} · took {minutes}m {secs}s"},
        }
        ok, message = self._discord_post(settings, {"username": "VOD to Media Library", "embeds": [embed]})
        if ok is False:
            logger.warning(message)

    def _test_discord(self, settings, logger):
        ok, message = self._discord_post(settings, {
            "username": "VOD to Media Library",
            "embeds": [{"title": "Test message", "color": 0x3498DB,
                        "description": "Run summaries from VOD to Media Library will appear here.",
                        "footer": {"text": f"VOD to Media Library v{self.version}"}}],
        })
        (logger.info if ok else logger.warning)(message)
        return {"status": "ok" if ok else "error", "message": message if ok is not None else message}

    def _configure_run(self, settings: Dict[str, Any], logger) -> None:
        """Load the naming options for this run onto the instance.

        Kept on the instance rather than threaded through every call: the
        title helpers are called from a dozen places, including worker
        threads, and all of them need the same answer for one run.
        """
        self._title_strip_builtin = bool(settings.get("strip_provider_tags", False))
        self._title_strip_custom = tuple(
            self._compile_title_strips(settings.get("title_strip_prefixes"), logger))
        self._title_tag = (settings.get("title_tag") or "").strip()
        pos = (settings.get("title_tag_position") or "suffix").strip().lower()
        self._title_tag_position = "prefix" if pos == "prefix" else "suffix"
        self._external_cache = {}
        self._tmdb = None
        if settings.get("name_from_tmdb", False):
            key = (settings.get("tmdb_api_key") or "").strip()
            if not key:
                logger.warning(
                    "`Use TMDB names` is ON but `TMDB API key` is empty — "
                    "using provider names.")
            else:
                self._tmdb = _TmdbNamer(
                    key, settings.get("tmdb_language"),
                    self._state_file(settings, "tmdb-names.json"), logger)

    def _state_file(self, settings, filename, kind="movies"):
        """Path of a plugin state file in the hidden `.vod2mlib` folder of an
        output root. Jellyfin, Emby and Plex all skip dot-folders. Falls back
        to the other root when the preferred one doesn't exist yet; None when
        neither does (state is then kept in memory for this run only)."""
        movies = settings.get("root_folder", "/VODS/Movies")
        series = settings.get("series_root_folder", "/VODS/Series")
        roots = (movies, series) if kind == "movies" else (series, movies)
        for root in roots:
            if root and os.path.isdir(root):
                return os.path.join(root, ".vod2mlib", filename)
        return None

    def _compile_title_strips(self, raw, logger=None):
        """Parse `Extra title prefixes to strip` into compiled patterns.

        Plain entries are literal, case-sensitive, start-of-title prefixes;
        trailing separators after them go too. An entry that ends in a letter
        or digit must end at a word boundary, so `TOP` can't eat `TOPGUN`.
        `re:` entries are regexes removed wherever they match.
        """
        out = []
        # Split on commas, but not the one inside a {m,n} regex quantifier.
        for entry in re.split(r",(?![^{}]*\})|\n", raw or ""):
            entry = entry.strip()
            if not entry:
                continue
            if entry.startswith("re:"):
                try:
                    out.append(re.compile(entry[3:]))
                except re.error as e:
                    if logger:
                        logger.warning("Ignoring invalid title regex %r: %s", entry, e)
                continue
            boundary = r"(?![A-Za-z0-9])" if entry[-1].isalnum() else ""
            out.append(re.compile(r"^\s*" + re.escape(entry) + boundary + r"[\s\-|:]*"))
        return out

    def _strip_provider_tags(self, title):
        """Remove provider tags per the naming settings (#21). A no-op unless
        `Strip provider tags` or `Extra title prefixes` is set. Repeats until
        stable, so stacked tags (`4K-TOP - -D+ - Title`) all go. Never returns
        a title with no letters or digits left — it keeps the original."""
        if not title or not (self._title_strip_builtin or self._title_strip_custom):
            return title
        prev, out = None, title
        while prev != out:
            prev = out
            if self._title_strip_builtin:
                out = self._BUILTIN_PROVIDER_TAG_RE.sub("", out)
            for pat in self._title_strip_custom:
                out = pat.sub("", out)
            out = re.sub(r"\s{2,}", " ", out).strip()
        return out if any(ch.isalnum() for ch in out) else title

    def _tmdb_name(self, obj, kind):
        """(title, year) from TMDB for a Movie (`movie`) or Series (`tv`), or
        None when TMDB naming is off, there's no TMDB id, or no answer."""
        if self._tmdb is None:
            return None
        tmdb_id = str(getattr(obj, "tmdb_id", "") or "").strip()
        if not tmdb_id.isdigit():
            return None
        hit = self._tmdb.lookup(kind, tmdb_id)
        if not hit or not hit[0]:
            return None
        return hit

    def _apply_title_tag(self, title):
        """Add the `Add tag to NFO titles` text (#19)."""
        tag = self._title_tag
        if not tag or not title:
            return title
        return f"{tag} {title}" if self._title_tag_position == "prefix" else f"{title} {tag}"

    def _title_tag_element(self):
        """The tag as an NFO <tag> value: brackets and surrounding junk off."""
        return self._title_tag.strip(" []()<>{}|-") if self._title_tag else ""

    def _category_subfolder(self, category_name: str, nest: bool) -> str:
        """Return the category subfolder segment to insert into a path.

        Returns "" when nest is False (caller should not insert a layer).
        Returns the sanitised raw category name when nest is True and a
        category is provided. Returns "Unassigned" when nest is True but
        no category is available.
        """
        if not nest:
            return ""
        cat = (category_name or "").strip()
        if not cat:
            return "Unassigned"
        return self._sanitize_filename(cat)

    def _language_subfolder(self, lang_code, nest: bool) -> str:
        """Return the language subfolder segment to insert into a path.

        Returns "" when nest is False (caller should not insert a layer).
        Returns the human-readable display name (e.g. "Spanish") when nest is
        True and a language was detected on the title (same detection as
        `nfo_write_language` / `language_filename_suffix` — see
        `_extract_language_prefix`). Returns "Unknown Language" when nest is
        True but no language prefix was detected — mirrors `Unassigned` for
        `_category_subfolder`.
        """
        if not nest:
            return ""
        if not lang_code:
            return "Unknown Language"
        return self._sanitize_filename(self._language_display_name(lang_code))

    def _movie_target_paths(self, movie, root_folder: str, category_name: str = "", nest: bool = False, append_tmdb_id: bool = False, tmdb_tag_format: str = "plex", language_suffix: bool = False, language_nest: bool = False):
        """Compute the (folder_path, strm_filename, clean_name, year) for a movie.

        When nest=True the folder is wrapped in a category subfolder named
        by the raw M3U category (or 'Unassigned' if none).

        When append_tmdb_id=True AND the movie has a tmdb_id, the folder name
        gets a Plex/ChannelsDVR-friendly `{tmdb-NNN}` suffix for exact
        metadata matching. The strm filename inside the folder is NOT
        affected — only the folder name, since that's what scrapers read.

        When language_suffix=True AND a language prefix is detected on the raw
        title, the STRM filename (not the folder) gets a
        ` - [Language]` suffix per Jellyfin's Multiple Versions convention —
        see `_extract_language_prefix` / the `language_filename_suffix`
        setting for why this matters (it's what stops two different-language
        releases of the same title from colliding on one filename).

        When language_nest=True the folder is ALSO wrapped in a language
        subfolder (e.g. `Movies/Spanish/...`, or `Movies/Unknown Language/...`
        when no language prefix was detected) — see `_language_subfolder`.
        Inserted OUTSIDE (below) the category subfolder, so with both nesting
        options on the layout is `root/Category/Language/Title (Year)/`.
        """
        raw_name = movie.name or f"Unknown Movie {movie.id}"
        clean_name, title_year = self._extract_clean_name_and_year(raw_name)
        year = movie.year or title_year
        clean_name, year = self._strip_redundant_trailing_year(clean_name, year)
        tmdb = self._tmdb_name(movie, "movie")
        if tmdb:
            clean_name, year = tmdb[0], tmdb[1] or year
        safe = self._sanitize_filename(clean_name)
        base_name = f"{safe} ({year})" if year else safe
        lang_code = self._extract_language_prefix(raw_name) if (language_suffix or language_nest) else None
        strm_stem = base_name
        if language_suffix and lang_code:
            strm_stem = f"{base_name} - [{self._language_display_name(lang_code)}]"
        strm_filename = f"{strm_stem}.strm"
        folder_name = self._apply_tmdb_suffix(base_name, movie, append_tmdb_id, tmdb_tag_format)
        cat_segment = self._category_subfolder(category_name, nest)
        lang_segment = self._language_subfolder(lang_code, language_nest)
        segments = [s for s in (cat_segment, lang_segment) if s]
        folder_path = os.path.join(root_folder, *segments, folder_name) if segments else os.path.join(root_folder, folder_name)
        return folder_path, strm_filename, clean_name, year

    def _strip_redundant_trailing_year(self, name, year):
        """Remove a bare trailing year a provider stuffed into the title, so it
        doesn't get doubled against the `(YYYY)` suffix the plugin adds.

        Two modes:
          * If `year` is known and the title ends with that exact year
            (optionally after a separator), strip it — `Wicked: For Good - 2025`
            + year 2025 -> `Wicked: For Good`.
          * If `year` is None and the title ends with a plausible bare year
            (1900–2100), ADOPT it as the year and strip it — so
            `Wicked: For Good - 2025` with no DB year still yields a clean
            `Wicked: For Good (2025)/` folder.

        Guards:
          * `Blade Runner 2049` (DB year 2017) — trailing 2049 ≠ 2017, kept.
          * `Room 1408` (DB year 2007) — 1408 ≠ 2007 and < 1900, kept.
          * `1984` / `2012` where the year IS the whole title — never stripped
            to empty.

        Returns `(name, year)` — `year` may be newly adopted in mode two.
        """
        if not name:
            return name, year
        m = self._BARE_TRAILING_YEAR_RE.search(name)
        if not m:
            return name, year
        trailing = int(m.group(1))
        if year is None:
            if not (1900 <= trailing <= 2100):
                return name, year
            adopted = trailing
        elif trailing == year:
            adopted = year
        else:
            return name, year
        stripped = name[: m.start()].rstrip(" -–—_:.,").strip()
        if not stripped:
            # The year is the entire title (e.g. "1984", "2012") — keep it.
            return name, year
        return stripped, adopted

    def _parse_category_filter(self, category_filter):
        """Split the comma-separated category-filter setting into a clean list
        of non-empty prefixes. Pure/testable."""
        return [pfx.strip() for pfx in (category_filter or "").split(",") if pfx.strip()]

    def _matches_category_prefixes(self, category_name, prefixes) -> bool:
        """True when `category_name` starts with any of `prefixes`
        (case-insensitive). Mirrors the DB-side `category__name__istartswith`
        so the Scan diagnostic and the actual query agree.

        Content with no category never matches — which is why an include-only
        filter also drops uncategorised content.
        """
        if not prefixes:
            return False
        name = (category_name or "").strip().lower()
        if not name:
            return False
        return any(name.startswith(p.strip().lower()) for p in prefixes if p.strip())

    def _parse_language_filter(self, language_filter):
        """Clean, lower-cased list of ISO codes from either the `Only these
        languages` multi-select (a list) or the comma-separated string older
        versions saved — e.g. `"ES, en"` or `["ES", "en"]` -> `["es", "en"]`."""
        if isinstance(language_filter, (list, tuple)):
            items = language_filter
        else:
            items = (language_filter or "").split(",")
        return [str(code).strip().lower() for code in items if str(code).strip()]

    def _language_filter_codes(self, settings):
        """Codes from `Only these languages` (`language_sync`). Until that has
        been saved once, the comma-separated `language_filter` from versions
        before 2.1.0 still applies."""
        if settings.get("language_sync") is not None:
            return self._parse_language_filter(settings.get("language_sync"))
        return self._parse_language_filter(settings.get("language_filter"))

    def _progress(self, fraction, message):
        """Report progress to Dispatcharr's task view, within the current
        span (a full rescan splits 0-100 between its phases)."""
        callback = getattr(self, "_progress_cb", None)
        if not callback:
            return
        lo, hi = getattr(self, "_progress_span", (0, 100))
        fraction = max(0.0, min(1.0, fraction))
        try:
            callback(int(lo + (hi - lo) * fraction), message)
        except Exception:
            pass

    def get_fields(self, context):
        """Settings fields for Dispatcharr's settings page.

        The same as `fields`, except that a saved value missing from a
        dropdown's list (a timezone or language typed in by hand before these
        became dropdowns) is added to that list, so it still shows and stays
        selected. Falls back to `fields` on any error.
        """
        try:
            return self._fields_for((context or {}).get("settings") or {})
        except Exception:
            return self.fields

    # Provider and category lists for the dropdowns, cached per process.
    # Dispatcharr rebuilds the settings fields on every plugin discovery,
    # which can be every few seconds, and counting a large catalogue each
    # time is wasteful. Catalogue snapshot clears the cache.
    LIST_CACHE_SECONDS = 300
    _list_cache = {}

    def _cached(self, key, compute):
        hit = Plugin._list_cache.get(key)
        now = time.monotonic()
        if hit and now - hit[0] < self.LIST_CACHE_SECONDS:
            return hit[1]
        value = compute()
        Plugin._list_cache[key] = (now, value)
        return value

    def _vod_accounts(self):
        """[(id, name, is_active)] for every M3U account that has movies or
        series in Dispatcharr, by name. Empty when the database can't be read
        (as when Dispatcharr shows the plugin before enabling it)."""
        return self._cached("accounts", self._query_vod_accounts)

    def _query_vod_accounts(self):
        try:
            from apps.m3u.models import M3UAccount
            from apps.vod.models import M3UMovieRelation, M3USeriesRelation
        except ImportError:
            return []
        ids = set()
        for model in (M3UMovieRelation, M3USeriesRelation):
            ids.update(model.objects.values_list("m3u_account_id", flat=True).distinct())
        accounts = M3UAccount.objects.filter(id__in=ids).order_by("name")
        return [(a.id, a.name, a.is_active) for a in accounts]

    def _provider_options(self):
        try:
            accounts = self._vod_accounts()
        except Exception:
            return []
        return [{"value": str(account_id), "label": name if active else f"{name} (inactive)"}
                for account_id, name, active in accounts]

    def _provider_ids(self, settings):
        """Account IDs from `Only these providers`, or [] for all."""
        raw = settings.get("providers") or []
        if not isinstance(raw, (list, tuple)):
            raw = [raw]
        ids = []
        for value in raw:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        return ids

    def _apply_provider_filter(self, query, provider_ids):
        if not provider_ids:
            return query
        return query.filter(m3u_account_id__in=provider_ids)

    def _provider_names(self, provider_ids):
        if not provider_ids:
            return "(all)"
        try:
            names = {account_id: name for account_id, name, _ in self._vod_accounts()}
        except Exception:
            names = {}
        return ", ".join(names.get(i, f"#{i}") for i in provider_ids)

    def _fields_for(self, saved):
        fields = copy.deepcopy(self.fields)
        category_options = None
        for field in fields:
            if field.get("id") == "providers":
                field["options"] = self._provider_options()
            elif field.get("id") in ("categories_include", "categories_exclude"):
                if category_options is None:
                    category_options = self._category_options()
                field["options"] = copy.deepcopy(category_options)
            elif field.get("id") == "schedule_when" and saved.get("schedule_when") is None:
                # Before presets existed there was only the cron box: show
                # the matching preset, or Custom for anything else.
                cron = (saved.get("schedule_cron") or "").strip()
                presets = {o["value"] for o in field.get("options", [])}
                if cron:
                    field["default"] = cron if cron in presets else "custom"
        for field in fields:
            if field.get("type") not in ("select", "multiselect"):
                continue
            field_id = field.get("id")
            options = field.setdefault("options", [])
            known = {o.get("value") for o in options}
            values = saved.get(field_id)
            if field_id == "language_sync" and values is None:
                values = self._parse_language_filter(saved.get("language_filter"))
                if values:
                    field["default"] = values
            values = values if isinstance(values, list) else [values]
            for value in values:
                if isinstance(value, str) and value.strip() and value not in known:
                    if field_id == "language_sync":
                        label = self._language_display_name(value)
                    else:
                        label = value
                    if field_id == "providers":
                        label = f"Provider #{value}, no longer in Dispatcharr"
                    elif field_id in ("categories_include", "categories_exclude"):
                        label = f"{value} (not in the catalogue now)"
                    else:
                        label = f"{label} (saved)"
                    options.append({"value": value, "label": label})
                    known.add(value)
        return fields

    def _matches_language_filter(self, lang_code, allowed_codes, keep_untagged=False) -> bool:
        """True when `lang_code` (the result of `_extract_language_prefix`,
        already a lower-cased ISO code or None) is in `allowed_codes`.

        Empty `allowed_codes` means no filter is set — everything matches.
        When a filter IS set, a title with NO detected language prefix does
        NOT match (same "uncategorised is excluded by an include filter"
        convention as `_matches_category_prefixes`/`category_filter`)."""
        if not allowed_codes:
            return True
        if not lang_code:
            return keep_untagged
        return lang_code.lower() in allowed_codes

    def _apply_category_exclude(self, query, category_exclude):
        """Drop relations whose category name starts with any of the
        comma-separated prefixes (case-insensitive).

        Applied *after* the include filter. Content with no category is NOT
        excluded — only categories that explicitly match are dropped — so
        `category_exclude` is a safe way to say "everything except X" without
        silently losing uncategorised titles (issue #8).
        """
        prefixes = self._parse_category_filter(category_exclude)
        if not prefixes:
            return query
        from django.db.models import Q
        q = Q()
        for pfx in prefixes:
            q |= Q(category__name__istartswith=pfx)
        return query.exclude(q)

    def _category_names(self, settings, key):
        """Category names picked in a categories dropdown (exact names)."""
        raw = settings.get(key) or []
        if not isinstance(raw, (list, tuple)):
            raw = [raw]
        return [str(v) for v in raw if str(v).strip()]

    def _apply_category_names(self, query, include_names, exclude_names):
        """Exact-name category filters from the Filters dropdowns. An include
        list drops titles with no category; an exclude list never does."""
        if include_names:
            query = query.filter(category__name__in=include_names)
        if exclude_names:
            query = query.exclude(category__name__in=exclude_names)
        return query

    def _category_passes(self, name, inc_prefixes, exc_prefixes, inc_names, exc_names):
        """Whether a category survives every category filter (for the
        Catalogue snapshot's ✓/✗ marks; Generate filters in the query)."""
        if inc_prefixes and not self._matches_category_prefixes(name, inc_prefixes):
            return False
        if inc_names and name not in inc_names:
            return False
        if self._matches_category_prefixes(name, exc_prefixes):
            return False
        if name and name in exc_names:
            return False
        return True

    def _min_year(self, settings, key):
        """A minimum-year setting as an int; 0 (no limit) for blank or junk."""
        try:
            year = int(float(settings.get(key) or 0))
        except (TypeError, ValueError):
            return 0
        return year if year > 0 else 0

    def _title_year(self, obj):
        """A title's year: the database's, else one in its name."""
        year = getattr(obj, "year", None)
        if year:
            try:
                return int(year)
            except (TypeError, ValueError):
                pass
        return self._extract_clean_name_and_year(getattr(obj, "name", "") or "")[1]

    def _schedule_cron(self, settings):
        """The cron the schedule uses: the preset picked under When, or the
        custom cron. Before When existed, the custom cron was all there was."""
        when = (settings.get("schedule_when") or "").strip()
        if when and when != "custom":
            return when
        return (settings.get("schedule_cron") or "").strip() or "0 3 * * *"

    def _category_counts(self):
        """{category name: [movies, series]} on active accounts."""
        return self._cached("categories", self._query_category_counts)

    def _query_category_counts(self):
        from apps.vod.models import M3UMovieRelation, M3USeriesRelation
        from django.db.models import Count
        counts = {}
        for model, idx in ((M3UMovieRelation, 0), (M3USeriesRelation, 1)):
            for row in (model.objects.filter(m3u_account__is_active=True)
                        .values("category__name").annotate(n=Count("id"))):
                if row["category__name"]:
                    counts.setdefault(row["category__name"], [0, 0])[idx] += row["n"]
        return counts

    def _category_options(self):
        try:
            counts = self._category_counts()
        except Exception:
            return []
        return [{"value": name, "label": f"{name} ({mv + sr:,})"}
                for name, (mv, sr) in sorted(counts.items(), key=lambda kv: kv[0].lower())]

    def _apply_category_filter(self, query, category_filter):
        """Restrict an M3U relation queryset to categories whose name starts
        with any of the comma-separated prefixes (case-insensitive).

        Include-only: when a filter is set, relations with no category — or a
        category that doesn't match any prefix — are excluded. Empty filter is
        a no-op (generate everything). Composes with the active-account filter
        and the dedup ordering.
        """
        prefixes = self._parse_category_filter(category_filter)
        if not prefixes:
            return query
        from django.db.models import Q
        q = Q()
        for pfx in prefixes:
            q |= Q(category__name__istartswith=pfx)
        return query.filter(q)

    def _build_proxy_url(self, dispatcharr_url, content_type, uuid, stream_id, omit_stream_id=False):
        """Build a Dispatcharr VOD proxy URL for a .strm file.

        Omits the `?stream_id=` query parameter when `omit_stream_id` is set
        (or when no stream_id is available), letting Dispatcharr's VOD proxy
        pick / fail over across accounts by priority instead of being pinned
        to one relation — see #5 and Dispatcharr#1398. Included by default so
        existing behaviour is unchanged.
        """
        base = f"{dispatcharr_url}/proxy/vod/{content_type}/{uuid}"
        if omit_stream_id or not stream_id:
            return base
        return f"{base}?stream_id={stream_id}"

    def _apply_tmdb_suffix(self, base_name: str, obj, append_tmdb_id: bool, tag_format: str = "plex") -> str:
        """Append a TMDB id tag to a folder base name when the toggle is on and
        the object exposes a tmdb_id. Returns unchanged otherwise.

        The two media-server ecosystems use different conventions, and each
        ignores the other's (issue #9):

          * `plex`     -> `Title (Year) {tmdb-123}`   — Plex's Personal Media
            agent and ChannelsDVR's local-media scraper.
          * `jellyfin` -> `Title (Year) [tmdbid-123]` — Jellyfin and Emby.

        Defaults to `plex` because that's what pre-v1.16.1 releases emitted;
        changing an existing library's tag format renames every folder, so the
        switch has to be opt-in (see the setting's migration note).
        """
        if not append_tmdb_id:
            return base_name
        tmdb_id = (getattr(obj, "tmdb_id", "") or "").strip()
        if not tmdb_id:
            return base_name
        if (tag_format or "plex").strip().lower() == "jellyfin":
            return f"{base_name} [tmdbid-{tmdb_id}]"
        return f"{base_name} {{tmdb-{tmdb_id}}}"

    def _generate_movies(self, settings: Dict[str, Any], logger, refresh_urls: bool = False, rewrite_nfo: bool = False):
        """Generate movie .strm files according to batch size.

        Lazily walks M3UMovieRelation via iterator() so the batch limit is
        honoured even when most candidates are already-done. Stops scanning
        as soon as target_batch new files have been written.

        refresh_urls is an internal flag set by _rescan_all (and not a
        user-visible setting). When True, existing .strm files are rewritten
        with the current Dispatcharr URL; .nfo files are still preserved
        unless rewrite_nfo is also set (the Rewrite NFO files action).
        """
        root_folder = settings.get("root_folder", "/VODS/Movies")
        prune_removed = bool(settings.get("prune_removed", False))
        dispatcharr_url = (settings.get("dispatcharr_url") or "").rstrip("/")
        batch_size = settings.get("batch_size") or "250"
        generate_nfo = settings.get("generate_nfo", True)
        refresh_existing = bool(refresh_urls)
        nest_by_cat = bool(settings.get("nest_movies_by_category", False))
        dedupe_across_cats = bool(settings.get("dedupe_movies_across_categories", False))
        append_tmdb_id = bool(settings.get("append_tmdb_id_to_folder", False))
        tmdb_tag_format = (settings.get("tmdb_tag_format") or "plex").strip().lower()
        omit_stream_id = bool(settings.get("omit_stream_id", False))
        category_filter = (settings.get("category_filter") or "").strip()
        category_exclude = (settings.get("category_exclude") or "").strip()
        provider_ids = self._provider_ids(settings)
        cat_include_names = self._category_names(settings, "categories_include")
        cat_exclude_names = self._category_names(settings, "categories_exclude")
        nfo_omit_title = bool(settings.get("nfo_omit_title", False))
        nfo_write_language = bool(settings.get("nfo_write_language", False))
        language_filename_suffix = bool(settings.get("language_filename_suffix", False))
        nest_by_lang = bool(settings.get("nest_movies_by_language", False))
        min_year = self._min_year(settings, "min_movie_year")
        language_filter_codes = self._language_filter_codes(settings)
        keep_untagged = (settings.get("language_untagged") or "skip") == "keep"
        lang_passed = 0
        language_filter = ", ".join(language_filter_codes)

        ok, err = self._validate_dispatcharr_url(dispatcharr_url, logger)
        if not ok:
            logger.error(err)
            return {"status": "error", "message": err}

        self._log_config(logger, {
            "Root Folder": root_folder,
            "Dispatcharr URL": self._mask_url(dispatcharr_url),
            "Batch Size": batch_size,
            "Generate NFO": "Yes" if generate_nfo else "No",
            "Refresh Existing": "Yes" if refresh_existing else "No",
            "Nest by category": "Yes" if nest_by_cat else "No",
            "Dedupe across cats": "Yes" if dedupe_across_cats else "No",
            "Append TMDB ID": ("Yes (%s)" % tmdb_tag_format) if append_tmdb_id else "No",
            "Providers": self._provider_names(provider_ids),
            "Categories": ", ".join(cat_include_names) or "(all)",
            "Skipped categories": ", ".join(cat_exclude_names) or "(none)",
            "Category filter": category_filter or "(all)",
            "Category exclude": category_exclude or "(none)",
            "Write language tag": "Yes" if nfo_write_language else "No",
            "Language filename suffix": "Yes" if language_filename_suffix else "No",
            "Nest by language": "Yes" if nest_by_lang else "No",
            "Language sync filter": language_filter or "(all)",
            "Remove dropped titles": "Yes" if prune_removed else "No",
            "Rewrite NFO files": "Yes" if rewrite_nfo else "No",
        })

        try:
            from apps.vod.models import M3UMovieRelation
        except ImportError as e:
            logger.error("Failed to import models: %s", e)
            return {"status": "error", "message": f"Import error: {e}"}

        try:
            # Only generate for relations on an ACTIVE M3U account — content
            # whose provider was deactivated upstream must not produce .strm
            # files (they'd point at a dead provider). Matches the scan totals.
            query = (
                M3UMovieRelation.objects
                .select_related('movie', 'm3u_account', 'category')
                .filter(m3u_account__is_active=True)
            )
            query = self._apply_provider_filter(query, provider_ids)
            query = self._apply_category_names(query, cat_include_names, cat_exclude_names)
            query = self._apply_category_filter(query, category_filter)
            query = self._apply_category_exclude(query, category_exclude)
            if dedupe_across_cats:
                # Deterministic "first category wins" requires a stable sort.
                # Alphabetical by category name, then relation id as a tiebreaker.
                # Only applied when the toggle is ON so we don't penalise normal
                # iteration with an unnecessary ORDER BY on the relation table.
                query = query.order_by('category__name', 'id')
            total_count = query.count()
            if total_count == 0:
                # Don't just say "nothing found" — if a filter is set it's
                # almost certainly the cause, and users mistake the category
                # name for the title prefix their provider shows (#8).
                if category_filter or category_exclude or cat_include_names or cat_exclude_names:
                    msg = (
                        "No movies matched your category filters — nothing generated. "
                        "Run 'Catalogue snapshot' to see the real category names "
                        "(the filter matches the CATEGORY name, not the movie title)."
                    )
                    logger.warning(msg)
                    return {"status": "ok", "message": msg, "processed": 0, "filtered_out": True}
                return {"status": "ok", "message": "No movies found to process", "processed": 0}
            target_batch = total_count if batch_size == "all" else int(batch_size)
            logger.info("Total relations: %d. Target batch: %s", total_count, "all" if batch_size == "all" else target_batch)
        except Exception as e:
            logger.error("Database query failed: %s", e)
            return {"status": "error", "message": f"Database error: {e}"}

        problem = self._prepare_root(root_folder)
        if problem:
            logger.error(problem)
            return {"status": "error", "message": problem}

        created_strm = 0
        refreshed_strm = 0
        unchanged_strm = 0
        missing_tmdb_id = 0
        created_nfo = 0
        skipped = 0
        deduped = 0
        lang_filtered = 0
        year_filtered = 0
        errors = 0
        scanned = 0
        rewritten_nfo = 0
        external_skipped = 0
        external_removed = 0
        walk_complete = True
        write_failures = 0
        abort_message = None
        # Every .strm this run says should exist; the prune deletes the rest.
        expected_strm = set()
        external = self._external_index(settings, "movies", logger)

        # seen-set is only used when dedupe is on; kept as None otherwise so the
        # membership check short-circuits cheaply for everyone else.
        seen_movie_uuids = set() if dedupe_across_cats else None

        logger.info("Processing movies:")
        logger.info("-" * 60)

        for relation in query.iterator():
            scanned += 1
            if scanned % 100 == 0:
                self._progress(scanned / total_count, f"Movies: {scanned:,} of {total_count:,} checked")
            movie = relation.movie
            if seen_movie_uuids is not None:
                if movie.uuid in seen_movie_uuids:
                    # Same movie already written under an earlier-alphabetical
                    # category. Skip — counts under `deduped` not `skipped`.
                    deduped += 1
                    continue
                seen_movie_uuids.add(movie.uuid)
            if language_filter_codes:
                detected_lang, _ = self._detect_language(
                    movie.name, relation.category.name if relation.category else "")
                if not self._matches_language_filter(detected_lang, language_filter_codes, keep_untagged):
                    lang_filtered += 1
                    continue
                lang_passed += 1
            if min_year:
                title_year = self._title_year(movie)
                if title_year and title_year < min_year:
                    year_filtered += 1
                    continue
            cat_name = relation.category.name if relation.category else ""
            # Track titles the TMDB tag can't be applied to, so "I ticked the
            # box and nothing changed" isn't silent (reported by @drahmed86).
            if append_tmdb_id and not (getattr(movie, "tmdb_id", "") or "").strip():
                missing_tmdb_id += 1
            movie_folder, strm_filename, movie_name, year = self._movie_target_paths(
                movie, root_folder, cat_name, nest_by_cat, append_tmdb_id, tmdb_tag_format, language_filename_suffix, nest_by_lang,
            )
            strm_path = os.path.join(movie_folder, strm_filename)
            if external and self._in_external_index(movie, external):
                external_skipped += 1
                if os.path.isfile(strm_path):
                    gone = self._delete_stale(root_folder, [strm_path], logger)
                    if gone["strm"]:
                        external_removed += 1
                        logger.info("  − %s (%s): in your external library, removed from VOD folder", movie_name, year or "—")
                continue
            expected_strm.add(os.path.normpath(strm_path))
            is_existing = os.path.exists(strm_path)

            if is_existing and not refresh_existing:
                skipped += 1
                continue

            proxy_url = self._build_proxy_url(
                dispatcharr_url, "movie", movie.uuid, relation.stream_id, omit_stream_id,
            )
            written = created_strm + refreshed_strm
            log_this = (written + 1) % self.LOG_EVERY == 1 or written < self.LOG_FIRST_N
            if log_this:
                logger.info("")
                logger.info("[%d of %d] %s (%s)", scanned, total_count, movie_name, year or "—")

            try:
                os.makedirs(movie_folder, exist_ok=True)
                changed = self._write_if_different_preserve_times(strm_path, proxy_url)
                if not changed:
                    unchanged_strm += 1
                elif is_existing:
                    refreshed_strm += 1
                else:
                    created_strm += 1

                wrote_nfo = False
                if generate_nfo:
                    nfo_filename = strm_filename.replace('.strm', '.nfo')
                    nfo_path = os.path.join(movie_folder, nfo_filename)
                    category_name = relation.category.name if relation.category else ""
                    nfo_result = self._write_nfo(
                        nfo_path,
                        lambda: self._generate_nfo(movie, category_name, nfo_omit_title, nfo_write_language),
                        rewrite_nfo,
                    )
                    if nfo_result == "created":
                        created_nfo += 1
                        wrote_nfo = True
                    elif nfo_result == "rewritten":
                        rewritten_nfo += 1
                        wrote_nfo = True

                if log_this:
                    if changed:
                        logger.info("  ✓ wrote .strm%s", " + .nfo" if wrote_nfo else "")
                    else:
                        logger.info("  · .strm already current (mtime preserved)%s", " + wrote .nfo" if wrote_nfo else "")
                write_failures = 0
            except OSError as e:
                logger.error("  ✗ %s: %s", movie_name, e)
                errors += 1
                if e.errno in self._UNWRITABLE_ERRNOS:
                    write_failures += 1
                    if write_failures >= self.WRITE_FAILURE_LIMIT:
                        abort_message = (
                            f"Stopped after {write_failures} write failures in a row: {e.strerror or e} "
                            f"under {root_folder}. Dispatcharr runs plugins as {self._who_am_i()}, which "
                            f"needs write access there.")
                        walk_complete = False
                        break

            if batch_size != "all":
                # In refresh mode an already-current file still counts as
                # "processed" for pacing, so the batch limit behaves as it did
                # before no-op writes were skipped (#11).
                limit_hit = (
                    (refreshed_strm + created_strm + unchanged_strm) >= target_batch
                    if refresh_existing
                    else created_strm >= target_batch
                )
                if limit_hit:
                    logger.info("")
                    if refresh_existing:
                        logger.info("Batch complete: %d new + %d refreshed .strm (scanned %d).", created_strm, refreshed_strm, scanned)
                    else:
                        logger.info("Batch complete: %d new .strm written (scanned %d, %d already done).", created_strm, scanned, skipped)
                    walk_complete = scanned >= total_count
                    break

        if abort_message:
            logger.error(abort_message)
            return {"status": "error", "message": abort_message, "created_strm": created_strm,
                    "errors": errors, "scanned": scanned, "total_in_db": total_count}

        prune = None
        if prune_removed:
            prune = self._prune_library(
                "movies", root_folder, walk_complete, logger,
                lambda: self._collect_stale_movies(root_folder, expected_strm),
            )

        logger.info("")
        logger.info("=" * 60)
        logger.info("SUMMARY:")
        logger.info("  Total relations: %d", total_count)
        logger.info("  Scanned:         %d", scanned)
        logger.info("  Already on disk: %d", skipped)
        if dedupe_across_cats:
            logger.info("  Deduped (multi-cat): %d", deduped)
        if language_filter_codes:
            logger.info("  Skipped (language filter): %d", lang_filtered)
        if year_filtered:
            logger.info("  Skipped (older than %d): %d", min_year, year_filtered)
        logger.info("  .strm created:   %d", created_strm)
        if refresh_existing:
            logger.info("  .strm refreshed: %d  (URL changed)", refreshed_strm)
            logger.info("  .strm unchanged: %d  (skipped, mtime preserved)", unchanged_strm)
        if generate_nfo:
            logger.info("  .nfo created:    %d", created_nfo)
            if rewrite_nfo:
                logger.info("  .nfo rewritten:  %d", rewritten_nfo)
        if external is not None:
            logger.info("  In external library (skipped): %d  (%d removed from VOD folder)", external_skipped, external_removed)
        if prune is not None:
            logger.info("  Dropped titles removed: %d .strm", prune["strm"])
        logger.info("  Errors:          %d", errors)
        if append_tmdb_id and missing_tmdb_id:
            logger.warning(
                "  ⚠ %d title(s) had no TMDB ID, so no {tmdb-…} tag was added to those "
                "folders — your provider didn't supply one. This is not a plugin error.",
                missing_tmdb_id,
            )
        logger.info("=" * 60)

        summary_msg = f"Wrote {created_strm} new .strm files"
        if refresh_existing and refreshed_strm:
            summary_msg += f", refreshed {refreshed_strm}"
        if refresh_existing and unchanged_strm:
            summary_msg += f", {unchanged_strm} already current"
        if generate_nfo and created_nfo:
            summary_msg += f" + {created_nfo} .nfo"
        if skipped:
            summary_msg += f" ({skipped} already on disk)"
        if dedupe_across_cats and deduped:
            summary_msg += f", deduped {deduped} multi-category duplicates"
        if language_filter_codes and lang_filtered:
            summary_msg += f", {lang_filtered} skipped by language filter"
            if not lang_passed:
                hint = self._language_filter_hint("movie")
                logger.warning(hint)
                summary_msg += f". {hint}"
        if year_filtered:
            summary_msg += f", {year_filtered} older than {min_year} skipped"
        if rewritten_nfo:
            summary_msg += f", rewrote {rewritten_nfo} .nfo"
        if external_skipped:
            summary_msg += f", {external_skipped} in external library"
        if prune and prune["strm"]:
            summary_msg += f", removed {prune['strm']} dropped title(s)"
        if prune and prune["refused"]:
            summary_msg += " (removal of dropped titles refused — see log)"

        return {
            "status": "ok",
            "message": summary_msg,
            "rewritten_nfo": rewritten_nfo,
            "external_skipped": external_skipped,
            "external_removed": external_removed,
            "pruned": prune,
            "total_in_db": total_count,
            "scanned": scanned,
            "created_strm": created_strm,
            "refreshed_strm": refreshed_strm,
            "unchanged_strm": unchanged_strm,
            "missing_tmdb_id": missing_tmdb_id,
            "created_nfo": created_nfo if generate_nfo else 0,
            "skipped": skipped,
            "deduped": deduped,
            "lang_filtered": lang_filtered,
            "year_filtered": year_filtered,
            "errors": errors,
        }
    
    def _series_target_folder(self, series, series_root: str, category_name: str = "", nest: bool = False, append_tmdb_id: bool = False, tmdb_tag_format: str = "plex", language_suffix: bool = False, language_nest: bool = False):
        """Compute the target folder for a series. Returns (folder_path, clean_name, year).

        When nest=True the folder is wrapped in a category subfolder named
        by the raw M3U category (or 'Unassigned' if none).

        When append_tmdb_id=True AND the series has a tmdb_id, the folder name
        gets a `{tmdb-NNN}` suffix for Plex/ChannelsDVR exact matching. See
        `_apply_tmdb_suffix` for caveats around flipping the toggle on an
        existing library.

        When language_suffix=True AND a language prefix is detected on the raw
        name, a ` [Language]` tag is folded into the FOLDER name itself (unlike
        movies, Jellyfin has no per-file version-grouping for a whole TV show,
        so each language has to be a distinct folder/library entry rather than
        a suffixed file within one folder) — see the `language_filename_suffix`
        setting for why (prevents two different-language releases of the same
        show from colliding on one folder and interleaving episodes).

        When language_nest=True the folder is ALSO wrapped in a language
        subfolder (e.g. `Series/Spanish/...`, or `Series/Unknown Language/...`
        when no language prefix was detected) — see `_language_subfolder`.
        Inserted OUTSIDE (below) the category subfolder, same order as movies.
        """
        raw_name = series.name or f"Unknown Series {series.id}"
        clean_name, title_year = self._extract_clean_name_and_year(raw_name)
        year = series.year or title_year
        clean_name, year = self._strip_redundant_trailing_year(clean_name, year)
        tmdb = self._tmdb_name(series, "tv")
        if tmdb:
            clean_name, year = tmdb[0], tmdb[1] or year
        safe = self._sanitize_filename(clean_name)
        base_name = f"{safe} ({year})" if year else safe
        lang_code = self._extract_language_prefix(raw_name) if (language_suffix or language_nest) else None
        if language_suffix and lang_code:
            base_name = f"{base_name} [{self._language_display_name(lang_code)}]"
        folder_name = self._apply_tmdb_suffix(base_name, series, append_tmdb_id, tmdb_tag_format)
        cat_segment = self._category_subfolder(category_name, nest)
        lang_segment = self._language_subfolder(lang_code, language_nest)
        segments = [s for s in (cat_segment, lang_segment) if s]
        if segments:
            return os.path.join(series_root, *segments, folder_name), clean_name, year
        return os.path.join(series_root, folder_name), clean_name, year

    def _series_already_processed(self, series_folder: str) -> bool:
        """A series is considered processed if its folder contains any 'Season ...' subdir."""
        if not os.path.isdir(series_folder):
            return False
        try:
            return any(
                item.startswith("Season") and os.path.isdir(os.path.join(series_folder, item))
                for item in os.listdir(series_folder)
            )
        except OSError:
            return False

    def _generate_series(self, settings: Dict[str, Any], logger):
        """Generate series .strm files with episodes using parallel processing."""
        series_root = settings.get("series_root_folder", "/VODS/Series")
        prune_removed = bool(settings.get("prune_removed", False))
        rewrite_nfo = bool(settings.get("_rewrite_nfo", False))
        dispatcharr_url = (settings.get("dispatcharr_url") or "").rstrip("/")
        batch_size = settings.get("series_batch_size") or "10"
        generate_nfo = settings.get("generate_series_nfo", True)
        refresh_existing = bool(settings.get("refresh_existing", False))
        nest_by_cat = bool(settings.get("nest_series_by_category", False))
        dedupe_across_cats = bool(settings.get("dedupe_series_across_categories", False))
        append_tmdb_id = bool(settings.get("append_tmdb_id_to_folder", False))
        tmdb_tag_format = (settings.get("tmdb_tag_format") or "plex").strip().lower()
        omit_stream_id = bool(settings.get("omit_stream_id", False))
        category_filter = (settings.get("category_filter") or "").strip()
        category_exclude = (settings.get("category_exclude") or "").strip()
        provider_ids = self._provider_ids(settings)
        cat_include_names = self._category_names(settings, "categories_include")
        cat_exclude_names = self._category_names(settings, "categories_exclude")
        nfo_omit_title = bool(settings.get("nfo_omit_title", False))
        nfo_write_language = bool(settings.get("nfo_write_language", False))
        language_filename_suffix = bool(settings.get("language_filename_suffix", False))
        nest_by_lang = bool(settings.get("nest_series_by_language", False))
        min_year = self._min_year(settings, "min_series_year")
        language_filter_codes = self._language_filter_codes(settings)
        keep_untagged = (settings.get("language_untagged") or "skip") == "keep"
        lang_passed = 0
        language_filter = ", ".join(language_filter_codes)

        ok, err = self._validate_dispatcharr_url(dispatcharr_url, logger)
        if not ok:
            logger.error(err)
            return {"status": "error", "message": err}

        self._log_config(logger, {
            "Series Root": series_root,
            "Dispatcharr URL": self._mask_url(dispatcharr_url),
            "Batch Size": batch_size,
            "Generate NFO": "Yes" if generate_nfo else "No",
            "Refresh Existing": "Yes" if refresh_existing else "No",
            "Nest by category": "Yes" if nest_by_cat else "No",
            "Dedupe across cats": "Yes" if dedupe_across_cats else "No",
            "Providers": self._provider_names(provider_ids),
            "Categories": ", ".join(cat_include_names) or "(all)",
            "Skipped categories": ", ".join(cat_exclude_names) or "(none)",
            "Category filter": category_filter or "(all)",
            "Category exclude": category_exclude or "(none)",
            "Write language tag": "Yes" if nfo_write_language else "No",
            "Language filename suffix": "Yes" if language_filename_suffix else "No",
            "Nest by language": "Yes" if nest_by_lang else "No",
            "Language sync filter": language_filter or "(all)",
            "Remove dropped titles": "Yes" if prune_removed else "No",
            "Rewrite NFO files": "Yes" if rewrite_nfo else "No",
            "Workers": self.MAX_WORKERS,
        })

        try:
            from apps.vod.models import M3USeriesRelation
        except ImportError as e:
            logger.error("Failed to import models: %s", e)
            return {"status": "error", "message": f"Import error: {e}"}

        try:
            # Active-account filter — see _generate_movies. Deactivated providers
            # must not produce episode .strm files.
            query = (
                M3USeriesRelation.objects
                .select_related('series', 'm3u_account', 'category')
                .filter(m3u_account__is_active=True)
            )
            query = self._apply_provider_filter(query, provider_ids)
            query = self._apply_category_names(query, cat_include_names, cat_exclude_names)
            query = self._apply_category_filter(query, category_filter)
            query = self._apply_category_exclude(query, category_exclude)
            if dedupe_across_cats:
                # See _generate_movies for rationale — deterministic
                # alphabetical-by-category-name ordering so "first category wins"
                # is repeatable across runs.
                query = query.order_by('category__name', 'id')
            total_count = query.count()

            if batch_size == "all":
                target_batch = total_count
                logger.info("Mode: process ALL %d series", total_count)
            else:
                target_batch = int(batch_size)
                logger.info("Target batch size: %d (of %d total)", target_batch, total_count)

            if total_count == 0:
                if category_filter or category_exclude or cat_include_names or cat_exclude_names:
                    msg = (
                        "No series matched your category filters — nothing generated. "
                        "Run 'Catalogue snapshot' to see the real category names "
                        "(the filter matches the CATEGORY name, not the series title)."
                    )
                    logger.warning(msg)
                    return {"status": "ok", "message": msg, "filtered_out": True}
                return {"status": "ok", "message": "No series found"}
        except Exception as e:
            logger.error("Query failed: %s", e)
            return {"status": "error", "message": f"Database error: {e}"}

        problem = self._prepare_root(series_root)
        if problem:
            logger.error(problem)
            return {"status": "error", "message": problem}

        if refresh_existing:
            logger.info("Refresh-existing mode: scanning all series for new episodes...")
        else:
            logger.info("Filtering already-processed series...")
        to_process = []
        scanned = 0
        deduped = 0
        lang_filtered = 0
        year_filtered = 0
        external_skipped = 0
        external_removed = 0
        walk_complete = True
        expected_folders = set()
        external = self._external_index(settings, "series", logger)
        need_folder = (not refresh_existing) or prune_removed or external is not None
        series_root_real = os.path.realpath(series_root)
        seen_series_uuids = set() if dedupe_across_cats else None
        for series_rel in query.iterator():
            scanned += 1
            if scanned % 100 == 0:
                # Picking which series to process: the first tenth of the bar.
                self._progress(0.1 * scanned / total_count, f"Series: {scanned:,} of {total_count:,} checked")
            if seen_series_uuids is not None:
                if series_rel.series.uuid in seen_series_uuids:
                    # Same series tagged under multiple categories — already
                    # going to be processed under the alphabetically-first one.
                    deduped += 1
                    continue
                seen_series_uuids.add(series_rel.series.uuid)
            if language_filter_codes:
                detected_lang, _ = self._detect_language(
                    series_rel.series.name, series_rel.category.name if series_rel.category else "")
                if not self._matches_language_filter(detected_lang, language_filter_codes, keep_untagged):
                    lang_filtered += 1
                    continue
                lang_passed += 1
            if min_year:
                title_year = self._title_year(series_rel.series)
                if title_year and title_year < min_year:
                    year_filtered += 1
                    continue
            if need_folder:
                cat_name = series_rel.category.name if series_rel.category else ""
                folder, folder_name, _ = self._series_target_folder(
                    series_rel.series, series_root, cat_name, nest_by_cat, append_tmdb_id, tmdb_tag_format, language_filename_suffix, nest_by_lang,
                )
                if external and self._in_external_index(series_rel.series, external):
                    external_skipped += 1
                    if os.path.isdir(folder):
                        r = self._walk_and_cleanup_plugin_files(folder, logger)
                        self._rmdir_empty_upwards(folder, series_root_real)
                        if r["deleted_strm"]:
                            external_removed += 1
                            logger.info("  − %s: in your external library, removed %d episode(s) from VOD folder", folder_name, r["deleted_strm"])
                    continue
                expected_folders.add(os.path.normpath(folder))
                if not refresh_existing and self._series_already_processed(folder):
                    continue
            to_process.append(series_rel)
            if batch_size != "all" and len(to_process) >= target_batch:
                walk_complete = scanned >= total_count
                break

        skipped_pre = scanned - len(to_process) - deduped - lang_filtered - year_filtered - external_skipped
        if external is not None:
            logger.info("In external library (skipped): %d series (%d removed from VOD folder)", external_skipped, external_removed)
        if refresh_existing:
            logger.info("Scanned %d series; %d to evaluate this run", scanned, len(to_process))
        else:
            logger.info("Scanned %d series; %d already processed (skipped); %d to process this run", scanned, skipped_pre, len(to_process))
        if dedupe_across_cats and deduped:
            logger.info("Deduped %d multi-category series (only the first-encountered category survives).", deduped)
        if language_filter_codes and lang_filtered:
            logger.info("Skipped %d series by language filter.", lang_filtered)
            if not lang_passed:
                logger.warning(self._language_filter_hint("series"))
        if year_filtered:
            logger.info("Skipped %d series older than %d.", year_filtered, min_year)
        logger.info("")

        if not to_process:
            logger.info("Nothing to process.")
            if prune_removed:
                self._prune_library(
                    "series", series_root, walk_complete, logger,
                    lambda: self._collect_stale_series(series_root, expected_folders, {}, set()),
                )
            return {
                "status": "ok",
                "message": f"Nothing to process; {skipped_pre} series already done.",
                "series_processed": 0,
                "episodes_created": 0,
                "nfo_created": 0,
                "deduped": deduped,
                "lang_filtered": lang_filtered,
            "year_filtered": year_filtered,
                "errors": 0,
            }

        fetch_decisions = {}
        fetch_count = 0
        now_ts = time.time()
        for series_rel in to_process:
            reason = self._episode_fetch_reason(
                series_rel.custom_properties,
                getattr(series_rel, "last_episode_refresh", None),
                refresh_existing,
                now_ts,
            )
            fetch_decisions[series_rel.pk] = reason is not None
            if reason is not None:
                fetch_count += 1
        logger.info(
            "Provider episode fetches this run: %d of %d series (%d unchanged at the provider, using Dispatcharr's stored episodes)",
            fetch_count, len(to_process), len(to_process) - fetch_count,
        )
        if fetch_count:
            logger.info(
                "Fetches run one at a time, %.1fs apart, to stay within provider rate limits.",
                self.EPISODE_FETCH_MIN_INTERVAL,
            )

        created_strm = 0
        refreshed_strm = 0
        created_nfo = 0
        rewritten_nfo = 0
        errors = 0
        series_created = 0
        series_uptodate = 0
        failures = []
        # Episode files each processed series should hold, by series folder.
        # A folder where any worker failed or found no episodes is protected:
        # the prune won't touch episodes inside it this run.
        episodes_by_folder = {}
        protected_folders = set()

        logger.info("Processing %d series with %d parallel workers:", len(to_process), self.MAX_WORKERS)
        logger.info("-" * 60)

        with ThreadPoolExecutor(max_workers=self.MAX_WORKERS) as executor:
            futures = {
                executor.submit(
                    self._process_single_series,
                    series_rel,
                    dispatcharr_url,
                    generate_nfo,
                    series_root,
                    logger,
                    refresh_existing,
                    nest_by_cat,
                    append_tmdb_id,
                    omit_stream_id,
                    tmdb_tag_format,
                    nfo_omit_title,
                    fetch_decisions.get(series_rel.pk),
                    nfo_write_language,
                    language_filename_suffix,
                    nest_by_lang,
                    rewrite_nfo,
                ): series_rel
                for series_rel in to_process
            }

            for idx, future in enumerate(as_completed(futures), 1):
                series_rel = futures[future]
                self._progress(0.1 + 0.9 * idx / len(futures), f"Series: {idx:,} of {len(futures):,} processed")
                try:
                    result = future.result()
                except Exception as e:
                    name = getattr(getattr(series_rel, "series", None), "name", "?")
                    logger.error("[%d/%d] Worker raised for '%s': %s", idx, len(futures), name, e)
                    errors += 1
                    failures.append(f"{name}: {e}")
                    try:
                        cat = series_rel.category.name if series_rel.category else ""
                        folder, _, _ = self._series_target_folder(
                            series_rel.series, series_root, cat, nest_by_cat, append_tmdb_id,
                            tmdb_tag_format, language_filename_suffix, nest_by_lang,
                        )
                        protected_folders.add(os.path.normpath(folder))
                    except Exception:
                        walk_complete = False  # can't tell which folder: don't prune
                    continue

                folder = result.get("series_folder")
                if folder:
                    if "expected_files" in result:
                        episodes_by_folder.setdefault(folder, set()).update(result["expected_files"])
                    else:
                        protected_folders.add(folder)
                rewritten_nfo += result.get("nfo_rewritten", 0)

                if result.get("uptodate"):
                    series_uptodate += 1
                elif result.get("created"):
                    series_created += 1
                    created_strm += result["episodes"]
                    refreshed_strm += result.get("refreshed", 0)
                    created_nfo += result["nfo_files"]
                if "error" in result:
                    errors += 1
                    failures.append(f"{result.get('series_name', '?')}: {result['error']}")
                logger.info("[%d/%d] %s", idx, len(futures), result["message"])
        
        logger.info("")
        logger.info("=" * 60)
        logger.info("SUMMARY:")
        logger.info("  Series with new content: %d", series_created)
        logger.info("  Series up-to-date:       %d", series_uptodate)
        logger.info("  New episode .strm files: %d", created_strm)
        logger.info("  Provider fetches:        %d", fetch_count)
        if refresh_existing:
            logger.info("  Refreshed episode URLs:  %d", refreshed_strm)
        prune = None
        if prune_removed:
            prune = self._prune_library(
                "series", series_root, walk_complete, logger,
                lambda: self._collect_stale_series(series_root, expected_folders, episodes_by_folder, protected_folders),
            )

        if generate_nfo:
            logger.info("  New NFO files:           %d", created_nfo)
            if rewrite_nfo:
                logger.info("  Rewritten NFO files:     %d", rewritten_nfo)
        if prune is not None:
            logger.info("  Dropped episodes removed: %d .strm", prune["strm"])
        logger.info("  Errors:                  %d", errors)
        logger.info("=" * 60)

        if series_created == 0 and series_uptodate > 0:
            summary_msg = f"All {series_uptodate} evaluated series already up-to-date — no new episodes."
        else:
            summary_msg = f"Wrote {created_strm} new episodes across {series_created} series"
            if refresh_existing and refreshed_strm:
                summary_msg += f", refreshed {refreshed_strm} episode URL{'s' if refreshed_strm != 1 else ''}"
            if series_uptodate:
                summary_msg += f" ({series_uptodate} already up-to-date)"
            if generate_nfo and created_nfo:
                summary_msg += f" + {created_nfo} NFO"
        if rewritten_nfo:
            summary_msg += f", rewrote {rewritten_nfo} NFO"
        if external_skipped:
            summary_msg += f", {external_skipped} series in external library"
        if prune and prune["strm"]:
            summary_msg += f", removed {prune['strm']} dropped episode(s)"
        if prune and prune["refused"]:
            summary_msg += " (removal of dropped titles refused — see log)"

        if failures:
            logger.info("")
            logger.info("Failed series:")
            for f in failures[:20]:
                logger.info("  - %s", f)
            if len(failures) > 20:
                logger.info("  ... and %d more", len(failures) - 20)

        return {
            "status": "ok",
            "message": summary_msg,
            "series_processed": series_created,
            "series_uptodate": series_uptodate,
            "episodes_created": created_strm,
            "episodes_refreshed": refreshed_strm,
            "nfo_created": created_nfo if generate_nfo else 0,
            "provider_fetches": fetch_count,
            "deduped": deduped,
            "lang_filtered": lang_filtered,
            "year_filtered": year_filtered,
            "nfo_rewritten": rewritten_nfo,
            "external_skipped": external_skipped,
            "external_removed": external_removed,
            "pruned": prune,
            "errors": errors,
            "failures": failures,
        }

    def _episode_fetch_reason(self, custom_props, last_episode_refresh, refresh_existing, now_ts=None):
        """Why this series' episodes should be fetched from the provider, or None.

        A series Dispatcharr has never fetched episodes for always needs one.
        Otherwise only rescans (refresh_existing) fetch, and only when the
        provider's `last_modified` for the series (stored by Dispatcharr's VOD
        refresh in custom_properties.basic_data) is newer than our last fetch.
        Providers that don't send a usable `last_modified` are re-checked every
        EPISODE_RECHECK_FALLBACK_HOURS instead of on every run.
        """
        props = custom_props or {}
        if not props.get("episodes_fetched", False):
            return "never fetched"
        if not refresh_existing:
            return None
        if last_episode_refresh is None:
            return "no last fetch time"
        fetched_at = last_episode_refresh.timestamp()

        basic = props.get("basic_data") or {}
        try:
            modified_at = int(str(basic.get("last_modified") or "").strip())
        except ValueError:
            modified_at = 0
        if modified_at > 0:
            if modified_at >= fetched_at - self.EPISODE_CHANGE_SLACK_SECONDS:
                return "changed at provider"
            return None

        if now_ts is None:
            now_ts = time.time()
        if now_ts - fetched_at >= self.EPISODE_RECHECK_FALLBACK_HOURS * 3600:
            return "no provider change date, due for re-check"
        return None

    def _throttled_provider_call(self, fn, *args, **kwargs):
        """Run a provider request alone, at least EPISODE_FETCH_MIN_INTERVAL
        after the previous one finished. Shared by all worker threads, so the
        parallel series workers never hit the provider concurrently (#18)."""
        cls = type(self)
        with cls._provider_fetch_lock:
            wait = cls._provider_fetch_last + self.EPISODE_FETCH_MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                return fn(*args, **kwargs)
            finally:
                cls._provider_fetch_last = time.monotonic()

    def _process_single_series(self, series_rel, dispatcharr_url, generate_nfo, series_root, logger, refresh_existing=False, nest_by_cat=False, append_tmdb_id=False, omit_stream_id=False, tmdb_tag_format="plex", nfo_omit_title=False, fetch_episodes=None, nfo_write_language=False, language_filename_suffix=False, nest_by_lang=False, rewrite_nfo=False):
        """Process a single series. Idempotent: writes only missing episode files.

        With refresh_existing=False, callers should pre-filter already-done
        series for performance. With refresh_existing=True, every series is
        re-evaluated, and episodes are re-fetched from the provider for series
        the provider has changed (see _episode_fetch_reason), so newly-aired
        episodes are picked up. fetch_episodes overrides that decision; None
        means decide here.

        When nest_by_cat=True the series folder is wrapped in a subfolder
        named by the M3U category (raw, sanitised) or 'Unassigned'.
        """
        from apps.vod.models import M3UEpisodeRelation
        from apps.vod.tasks import refresh_series_episodes

        series = series_rel.series
        cat_name = series_rel.category.name if series_rel.category else ""
        series_folder, series_name, _year = self._series_target_folder(
            series, series_root, cat_name, nest_by_cat, append_tmdb_id, tmdb_tag_format, language_filename_suffix, nest_by_lang,
        )
        folder_key = os.path.normpath(series_folder)

        try:
            if fetch_episodes is None:
                fetch_episodes = self._episode_fetch_reason(
                    series_rel.custom_properties,
                    getattr(series_rel, "last_episode_refresh", None),
                    refresh_existing,
                ) is not None
            if fetch_episodes:
                try:
                    self._throttled_provider_call(
                        refresh_series_episodes,
                        account=series_rel.m3u_account,
                        series=series_rel.series,
                        external_series_id=series_rel.external_series_id,
                    )
                except Exception as fetch_err:
                    logger.warning("refresh_series_episodes failed for %s: %s", series_name, fetch_err)

            # `id` is a deterministic tiebreaker: without it the winner among
            # duplicate relations for one episode varies run to run, so the
            # same .strm would flip between provider URLs on every rescan.
            episode_rels = list(
                M3UEpisodeRelation.objects.filter(
                    m3u_account=series_rel.m3u_account,
                    episode__series=series,
                )
                .select_related('episode')
                .order_by('episode__season_number', 'episode__episode_number', 'id')
            )

            # One Episode can be reached by several relations. Every relation
            # resolves to the same filename (the name comes from the Episode),
            # so writing each one just rewrites the same path — and when
            # `omit_stream_id` is on the URLs are byte-identical too, since the
            # URL then depends only on the episode UUID. Keep the first
            # relation per episode. Reported by @rammboslice.
            episodes = []
            seen_episode_uuids = set()
            duplicate_rels = 0
            for rel in episode_rels:
                uuid = getattr(rel.episode, "uuid", None)
                if uuid is not None:
                    if uuid in seen_episode_uuids:
                        duplicate_rels += 1
                        continue
                    seen_episode_uuids.add(uuid)
                episodes.append(rel)
            if duplicate_rels:
                logger.info(
                    "%s - collapsed %d duplicate episode relation(s) to one file each",
                    series_name, duplicate_rels,
                )
            episode_count = len(episodes)
            
            if episode_count == 0:
                return {
                    "created": False,
                    "uptodate": False,
                    "series_folder": folder_key,
                    "series_name": series_name,
                    "episodes": 0,
                    "nfo_files": 0,
                    "message": f"{series_name} - No episodes found",
                }

            os.makedirs(series_folder, exist_ok=True)

            new_episodes = 0
            refreshed_episodes = 0
            unchanged_episodes = 0
            new_nfo = 0
            rewritten_nfo = 0
            season_listings = {}
            expected_files = set()

            if generate_nfo:
                tvshow_nfo_path = os.path.join(series_folder, "tvshow.nfo")
                category_name = series_rel.category.name if series_rel.category else ""
                nfo_result = self._write_nfo(
                    tvshow_nfo_path,
                    lambda: self._generate_tvshow_nfo(series, category_name, nfo_omit_title, nfo_write_language),
                    rewrite_nfo,
                )
                if nfo_result == "created":
                    new_nfo += 1
                elif nfo_result == "rewritten":
                    rewritten_nfo += 1

            for episode_rel in episodes:
                episode = episode_rel.episode
                season_num = episode.season_number or 0
                episode_num = episode.episode_number or 0

                season_folder_name = f"Season {season_num:02d}"
                season_folder = os.path.join(series_folder, season_folder_name)

                episode_prefix = f"{series_name} - S{season_num:02d}E{episode_num:02d}"
                episode_title = episode.name or ""
                if episode_title:
                    clean_title = self._clean_title(episode_title)
                    filename = f"{episode_prefix} - {clean_title}"
                else:
                    filename = episode_prefix
                filename = self._sanitize_filename(filename)
                # Keep the name already on disk. The title is not stable: with
                # two providers, Dispatcharr's shared Episode.name holds
                # whichever provider fetched last, so a fresh name would write
                # a second copy of the episode beside the first.
                existing_name = self._existing_episode_basename(
                    season_folder, self._sanitize_filename(episode_prefix), season_listings,
                )
                if existing_name:
                    filename = existing_name

                strm_path = os.path.join(season_folder, f"{filename}.strm")
                expected_files.add(os.path.normpath(strm_path))
                is_existing = os.path.isfile(strm_path)
                if is_existing and not refresh_existing:
                    continue

                os.makedirs(season_folder, exist_ok=True)
                proxy_url = self._build_proxy_url(
                    dispatcharr_url, "episode", episode.uuid, episode_rel.stream_id, omit_stream_id,
                )
                # Only write when the URL actually changed, preserving mtime so
                # media servers don't re-index the whole library (#11).
                changed = self._write_if_different_preserve_times(strm_path, proxy_url)
                if not changed:
                    unchanged_episodes += 1
                elif is_existing:
                    refreshed_episodes += 1
                else:
                    new_episodes += 1

                if generate_nfo:
                    nfo_path = os.path.join(season_folder, f"{filename}.nfo")
                    nfo_result = self._write_nfo(
                        nfo_path, lambda: self._generate_episode_nfo(episode), rewrite_nfo,
                    )
                    if nfo_result == "created":
                        new_nfo += 1
                    elif nfo_result == "rewritten":
                        rewritten_nfo += 1

            if new_episodes == 0 and refreshed_episodes == 0:
                return {
                    "created": False,
                    "uptodate": True,
                    "series_folder": folder_key,
                    "expected_files": expected_files,
                    "nfo_rewritten": rewritten_nfo,
                    "series_name": series_name,
                    "episodes": 0,
                    "refreshed": 0,
                    "unchanged": unchanged_episodes,
                    "nfo_files": new_nfo,
                    "message": f"{series_name} - up-to-date ({episode_count} episodes on disk)",
                }

            if new_episodes > 0:
                msg = f"{series_name} - +{new_episodes} new episode{'s' if new_episodes != 1 else ''}"
                if refreshed_episodes:
                    msg += f", {refreshed_episodes} refreshed"
            else:
                msg = f"{series_name} - refreshed {refreshed_episodes} episode URL{'s' if refreshed_episodes != 1 else ''}"

            return {
                "created": True,
                "uptodate": False,
                "series_folder": folder_key,
                "expected_files": expected_files,
                "nfo_rewritten": rewritten_nfo,
                "series_name": series_name,
                "episodes": new_episodes,
                "refreshed": refreshed_episodes,
                "unchanged": unchanged_episodes,
                "nfo_files": new_nfo,
                "message": msg,
            }

        except Exception as e:
            return {
                "created": False,
                "uptodate": False,
                "series_folder": folder_key,
                "series_name": series_name,
                "episodes": 0,
                "nfo_files": 0,
                "error": str(e),
                "message": f"{series_name} - ✗ Error: {e}",
            }
    
    # Write errors that mean "this folder isn't writable", not "this one
    # title is odd": after this many in a row, a run stops.
    WRITE_FAILURE_LIMIT = 20
    _UNWRITABLE_ERRNOS = (13, 1, 30, 28)  # EACCES, EPERM, EROFS, ENOSPC

    def _who_am_i(self):
        try:
            return f"user {os.getuid()}, group {os.getgid()}"
        except AttributeError:
            return "the Dispatcharr user"

    def _prepare_root(self, root):
        """Create the output root and prove the plugin can write in it.
        Returns None when fine, else a message saying what to fix."""
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as e:
            return (f"Can't create {root}: {e.strerror or e}. Check that the path is inside a folder "
                    f"mapped into the Dispatcharr container (volumes in docker-compose.yml), "
                    f"and that {self._who_am_i()} may write there.")
        probe = os.path.join(root, f".vod2mlib-write-test-{os.getpid()}")
        try:
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
        except OSError as e:
            return (f"Can't write to {root}: {e.strerror or e}. Dispatcharr runs plugins as "
                    f"{self._who_am_i()}, which needs write access there.")
        return None

    def _write_nfo(self, path, build, rewrite=False):
        """Write an NFO and say what happened: "created", "rewritten" or None.

        A missing NFO is always written. An existing one is left alone (so
        hand edits survive) unless `rewrite` is set, and even then only
        replaced when the content differs. `build` is called only when the
        content is actually needed. A rewrite deliberately gets a fresh mtime
        so the media server re-reads it.
        """
        if not os.path.isfile(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(build())
            return "created"
        if not rewrite:
            return None
        content = build()
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                if f.read().strip() == content.strip():
                    return None
        except OSError:
            pass
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return "rewritten"

    # ---- Remove titles the provider dropped (#16) --------------------------

    def _walk_strm(self, root):
        """Yield normalised paths of every .strm under root, skipping the
        plugin's own state folder."""
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != self.STATE_DIR]
            for name in filenames:
                if name.endswith(".strm"):
                    yield os.path.normpath(os.path.join(dirpath, name))

    def _collect_stale_movies(self, root, expected_strm):
        """(stale paths, total .strm count) for the movies root."""
        stale, total = [], 0
        for path in self._walk_strm(root):
            total += 1
            if path not in expected_strm:
                stale.append(path)
        return stale, total

    def _collect_stale_series(self, root, expected_folders, episodes_by_folder, protected):
        """(stale paths, total .strm count) for the series root.

        An episode is stale when its series folder is no longer expected at
        all, or when its series was processed cleanly this run and the
        episode wasn't among the files it produced. A `tvshow.nfo` in a
        folder that's no longer expected is stale too. Files outside the
        `<series>/Season NN/` layout the plugin writes are never touched.
        """
        stale, total = [], 0
        for path in self._walk_strm(root):
            season_dir = os.path.dirname(path)
            if not os.path.basename(season_dir).startswith("Season "):
                continue
            total += 1
            series_dir = os.path.dirname(season_dir)
            if series_dir not in expected_folders:
                stale.append(path)
            elif (series_dir in episodes_by_folder and series_dir not in protected
                  and path not in episodes_by_folder[series_dir]):
                stale.append(path)
        stale_dirs = {os.path.dirname(os.path.dirname(p)) for p in stale}
        for series_dir in stale_dirs:
            if series_dir not in expected_folders:
                nfo = os.path.join(series_dir, "tvshow.nfo")
                if os.path.isfile(nfo):
                    stale.append(nfo)
        return stale, total

    def _prune_library(self, label, root, walk_complete, logger, collect):
        """Delete what `collect()` reports as stale, if it is safe to.

        Returns {"strm", "nfo", "dirs", "refused", "skipped"}. Skipped when
        the run didn't see the whole catalogue (a batch limit cut it short);
        refused when it would delete more than PRUNE_MAX_FRACTION.
        """
        result = {"strm": 0, "nfo": 0, "dirs": 0, "refused": False, "skipped": False}
        logger.info("")
        if not walk_complete:
            result["skipped"] = True
            logger.info(
                "Remove dropped %s: skipped — this run stopped at the batch limit, so "
                "it didn't see the whole catalogue. Set the batch size to All.", label)
            return result
        if not os.path.isdir(root):
            return result
        stale, total = collect()
        stale_strm = sum(1 for p in stale if p.endswith(".strm"))
        if not stale:
            logger.info("Remove dropped %s: nothing to remove.", label)
            return result
        if total >= self.PRUNE_GUARD_MIN_FILES and stale_strm > total * self.PRUNE_MAX_FRACTION:
            result["refused"] = True
            logger.warning(
                "Remove dropped %s: REFUSED — %d of %d .strm files would be deleted "
                "(more than %d%%). That usually means a provider outage or a "
                "half-finished catalogue refresh, not real removals. Nothing was "
                "deleted. If you really did drop most of the library (a new "
                "filter, a removed provider), run `Delete generated movies` / `series` and Generate again.",
                label, stale_strm, total, int(self.PRUNE_MAX_FRACTION * 100))
            return result
        gone = self._delete_stale(root, stale, logger)
        result.update(gone)
        logger.info(
            "Remove dropped %s: deleted %d .strm + %d .nfo, removed %d empty folder(s).",
            label, gone["strm"], gone["nfo"], gone["dirs"])
        for path in sorted(p for p in stale if p.endswith(".strm"))[:self.LOG_FIRST_N]:
            logger.info("  − %s", os.path.relpath(path, root))
        if stale_strm > self.LOG_FIRST_N:
            logger.info("  ... and %d more", stale_strm - self.LOG_FIRST_N)
        return result

    def _delete_stale(self, root, paths, logger):
        """Delete plugin files (a .strm takes its same-named .nfo with it),
        then remove folders they leave empty, up to but never including root.
        Refuses anything outside root."""
        out = {"strm": 0, "nfo": 0, "dirs": 0}
        root_real = os.path.realpath(root)
        touched = set()
        for path in paths:
            real = os.path.realpath(path)
            if not real.startswith(root_real + os.sep):
                logger.error("Refusing to delete %s: outside %s", path, root)
                continue
            targets = [path]
            if path.endswith(".strm"):
                targets.append(path[:-len(".strm")] + ".nfo")
            for target in targets:
                if not os.path.isfile(target):
                    continue
                try:
                    os.remove(target)
                    out["strm" if target.endswith(".strm") else "nfo"] += 1
                except OSError as e:
                    logger.error("Failed to delete %s: %s", target, e)
            touched.add(os.path.dirname(path))
        for d in sorted(touched, key=len, reverse=True):
            out["dirs"] += self._rmdir_empty_upwards(d, root_real)
        return out

    def _rmdir_empty_upwards(self, path, root_real):
        """Remove path and then each parent while empty, stopping at root."""
        removed = 0
        path = os.path.normpath(path)
        while True:
            real = os.path.realpath(path)
            if real == root_real or not real.startswith(root_real + os.sep):
                break
            if not self._try_rmdir(path):
                break
            removed += 1
            path = os.path.dirname(path)
        return removed

    # ---- External library skip-list (#13) ----------------------------------

    def _parse_path_list(self, raw):
        return [p.strip() for p in re.split(r"[,;\n]", raw or "") if p.strip()]

    def _ids_from_text(self, text, tmdb, imdb):
        """Add TMDB / IMDb ids found in NFO text to the two sets."""
        for kind, value in self._NFO_UNIQUEID_RE.findall(text):
            self._add_id(kind, value, tmdb, imdb)
        for kind, value in self._NFO_LEGACY_ID_RE.findall(text):
            self._add_id(kind, value, tmdb, imdb)
        for value in self._NFO_PLAIN_ID_RE.findall(text):
            self._add_id("imdb", value, tmdb, imdb)

    def _ids_from_name(self, name, tmdb, imdb):
        found = False
        for kind, value in self._PATH_ID_TAG_RE.findall(name):
            found = self._add_id(kind, value, tmdb, imdb) or found
        return found

    def _add_id(self, kind, value, tmdb, imdb):
        kind, value = kind.lower(), value.strip().lower()
        if kind.startswith("tmdb") and value.isdigit():
            tmdb.add(value)
            return True
        if kind.startswith("imdb") and re.fullmatch(r"tt\d+", value):
            imdb.add(value)
            return True
        return False

    def _build_external_index(self, paths, kind, own_roots, logger):
        """Read-only scan of external libraries. Returns
        {"tmdb": set, "imdb": set, "titles": n}. A path that is, contains, or
        sits inside one of our own output roots is refused: indexing our own
        output would make Generate skip and delete everything."""
        tmdb, imdb = set(), set()
        titles = 0
        root_re = self._NFO_ROOT_RE[kind]
        own_real = [os.path.realpath(r) for r in own_roots if r]
        for path in paths:
            if not os.path.isdir(path):
                logger.warning("External %s library %s is not a folder in the container — skipped.", kind, path)
                continue
            real = os.path.realpath(path)
            clash = [o for o in own_real if real == o or real.startswith(o + os.sep) or o.startswith(real + os.sep)]
            if clash:
                logger.error(
                    "External %s library %s overlaps the plugin's own output folder %s — skipped. "
                    "Point it at your real media library instead.", kind, path, clash[0])
                continue
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                if self._ids_from_name(os.path.basename(dirpath), tmdb, imdb):
                    titles += 1
                for name in filenames:
                    lower = name.lower()
                    if kind == "movies" and not lower.endswith(".nfo"):
                        if self._ids_from_name(name, tmdb, imdb):
                            titles += 1
                        continue
                    if not lower.endswith(".nfo"):
                        continue
                    if kind == "series" and lower != "tvshow.nfo":
                        continue
                    try:
                        with open(os.path.join(dirpath, name), "r", encoding="utf-8", errors="ignore") as f:
                            text = f.read(self.EXTERNAL_NFO_READ_BYTES)
                    except OSError:
                        continue
                    if not root_re.search(text):
                        continue  # an episode/season NFO, or not an NFO at all
                    before = len(tmdb) + len(imdb)
                    self._ids_from_text(text, tmdb, imdb)
                    if len(tmdb) + len(imdb) > before:
                        titles += 1
        return {"tmdb": tmdb, "imdb": imdb, "titles": titles}

    def _external_index(self, settings, kind, logger, rebuild=False):
        """The external-library index for `movies` or `series`, or None when
        no external libraries are configured. Uses this run's copy, then the
        saved one; builds (and saves) it when asked to, when none is saved
        yet, or when the configured paths changed since it was saved."""
        key = "external_movie_libraries" if kind == "movies" else "external_series_libraries"
        paths = self._parse_path_list(settings.get(key))
        if not paths:
            return None
        cache = getattr(self, "_external_cache", None)
        if cache is None:
            cache = self._external_cache = {}
        if not rebuild and kind in cache:
            return cache[kind]
        state = self._state_file(settings, f"external-{kind}.json", kind)
        if not rebuild and state:
            try:
                with open(state, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("paths") == paths:
                    index = {"tmdb": set(saved.get("tmdb", [])), "imdb": set(saved.get("imdb", [])),
                             "titles": saved.get("titles", 0)}
                    cache[kind] = index
                    return index
            except (OSError, ValueError, AttributeError):
                pass
        own = (settings.get("root_folder", "/VODS/Movies"), settings.get("series_root_folder", "/VODS/Series"))
        started = time.time()
        index = self._build_external_index(paths, kind, own, logger)
        logger.info(
            "External %s libraries indexed: %d titles, %d TMDB + %d IMDb IDs (%.1fs).",
            kind, index["titles"], len(index["tmdb"]), len(index["imdb"]), time.time() - started)
        if state:
            try:
                os.makedirs(os.path.dirname(state), exist_ok=True)
                with open(state + ".tmp", "w", encoding="utf-8") as f:
                    json.dump({"paths": paths, "built_at": int(time.time()), "titles": index["titles"],
                               "tmdb": sorted(index["tmdb"]), "imdb": sorted(index["imdb"])}, f)
                os.replace(state + ".tmp", state)
            except OSError as e:
                logger.warning("Could not save external %s index: %s", kind, e)
        cache[kind] = index
        return index

    def _in_external_index(self, obj, index):
        tmdb = str(getattr(obj, "tmdb_id", "") or "").strip()
        if tmdb and tmdb in index["tmdb"]:
            return True
        imdb = str(getattr(obj, "imdb_id", "") or "").strip().lower()
        return bool(imdb) and imdb in index["imdb"]

    def _scan_external_libraries(self, settings, logger):
        """Action: rebuild both external-library indexes now."""
        results = {}
        for kind in ("movies", "series"):
            index = self._external_index(settings, kind, logger, rebuild=True)
            if index is not None:
                results[kind] = {"titles": index["titles"], "tmdb": len(index["tmdb"]), "imdb": len(index["imdb"])}
        if not results:
            msg = "No external libraries configured — set `External movie/series libraries` first."
            logger.info(msg)
            return {"status": "ok", "message": msg}
        parts = [f"{kind}: {r['titles']} titles ({r['tmdb']} TMDB, {r['imdb']} IMDb IDs)" for kind, r in results.items()]
        return {"status": "ok", "message": "Indexed external libraries — " + "; ".join(parts) + ". Next Generate skips them.", **results}

    def _delete_plugin_files_in_dir(self, dir_path: str, logger):
        """Delete only .strm and .nfo files in dir_path. Returns (strm_deleted, nfo_deleted, errors)."""
        strm = nfo = errors = 0
        try:
            entries = os.listdir(dir_path)
        except OSError as e:
            logger.error("Cannot list %s: %s", dir_path, e)
            return 0, 0, 1

        for name in entries:
            if not name.endswith(self._PLUGIN_FILE_SUFFIXES):
                continue
            path = os.path.join(dir_path, name)
            if not os.path.isfile(path):
                continue
            try:
                os.remove(path)
                if name.endswith('.strm'):
                    strm += 1
                else:
                    nfo += 1
            except OSError as e:
                logger.error("Failed to delete %s: %s", path, e)
                errors += 1
        return strm, nfo, errors

    def _try_rmdir(self, path: str) -> bool:
        """Remove path if it's an empty directory. Returns True if removed."""
        try:
            os.rmdir(path)
            return True
        except OSError:
            return False

    def _walk_and_cleanup_plugin_files(self, root: str, logger):
        """Recursively delete .strm/.nfo files under root, then bottom-up
        remove any directory that ends up empty (preserves root and any
        directory that still contains user-added files).

        Works for both flat (Movies/X/...) and nested (Movies/Cat/X/...)
        layouts because we walk the whole tree.
        """
        result = {
            "deleted_strm": 0,
            "deleted_nfo": 0,
            "removed_dirs": 0,
            "preserved_dirs": 0,
            "errors": 0,
            "scanned_dirs": 0,
        }
        if not os.path.isdir(root):
            return result

        # Pass 1: top-down — remove plugin files
        for dirpath, _, filenames in os.walk(root):
            result["scanned_dirs"] += 1
            for name in filenames:
                if not name.endswith(self._PLUGIN_FILE_SUFFIXES):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    os.remove(path)
                    if name.endswith('.strm'):
                        result["deleted_strm"] += 1
                    else:
                        result["deleted_nfo"] += 1
                except OSError as e:
                    logger.error("Failed to delete %s: %s", path, e)
                    result["errors"] += 1

        # Pass 2: bottom-up — rmdir any directory that is now empty.
        # We never remove the root itself.
        root_real = os.path.realpath(root)
        for dirpath, _, _ in os.walk(root, topdown=False):
            if os.path.realpath(dirpath) == root_real:
                continue
            if self._try_rmdir(dirpath):
                result["removed_dirs"] += 1
            else:
                result["preserved_dirs"] += 1
        return result

    def _log_config(self, logger, items: Dict[str, Any]) -> None:
        """Log a 'Configuration:' block with key/value pairs."""
        logger.info("")
        logger.info("Configuration:")
        for k, v in items.items():
            logger.info("  %s: %s", k, v)
        logger.info("")

    def _validate_dispatcharr_url(self, url: str, logger):
        """Validate the configured Dispatcharr URL before writing .strm files.

        Returns (ok, error_message). On ok=True a non-fatal warning may have
        been logged for localhost-style URLs (which work in narrow setups
        but break the typical case). On ok=False the caller should abort
        the action and surface error_message to the user.
        """
        url_clean = (url or "").strip()
        if not url_clean:
            return False, (
                "Dispatcharr URL is empty. Set it in the plugin Settings "
                "(and click Save) before running this action."
            )
        if url_clean == self.PLACEHOLDER_DISPATCHARR_URL:
            return False, (
                f"Dispatcharr URL is still the placeholder example "
                f"({self.PLACEHOLDER_DISPATCHARR_URL}). Update it to your "
                "actual Dispatcharr URL in Settings and click Save."
            )
        if "localhost" in url_clean.lower() or "127.0.0.1" in url_clean:
            logger.warning(
                "Dispatcharr URL contains localhost/127.0.0.1. This works "
                "only when your media server runs on the same host as "
                "Dispatcharr with shared network namespace (e.g. Docker "
                "host networking). Most setups need a routable LAN IP/"
                "hostname for the .strm files to play from another machine. "
                "Continuing anyway — verify playback after generation."
            )
        return True, None

    def _mask_url(self, url: str) -> str:
        """Mask the host portion of a URL for log output (keeps scheme + path)."""
        if not url:
            return url
        match = re.match(r'^(https?://)([^/]+)(/.*)?$', url)
        if not match:
            return url
        scheme, host, path = match.group(1), match.group(2), match.group(3) or ''
        if ':' in host:
            host_only, port = host.rsplit(':', 1)
            host_masked = '<host>' + ':' + port
        else:
            host_masked = '<host>'
        return scheme + host_masked + path

    def _cleanup_movies(self, settings: Dict[str, Any], logger):
        """Delete plugin-generated .strm and .nfo files under the movies root.

        Walks recursively so this works for both flat (Movies/X/...) and
        nested (Movies/Category/X/...) layouts. Empty folders are removed
        bottom-up; folders with user-added files are preserved.
        """
        root_folder = settings.get("root_folder", "/VODS/Movies")

        logger.info("=" * 60)
        logger.info("VOD2MLIB v%s — cleanup_movies", self.version)
        logger.info("Root: %s", root_folder)
        logger.info("=" * 60)
        logger.info("")

        if not os.path.exists(root_folder):
            logger.info("Root folder doesn't exist. Nothing to clean up.")
            return {"status": "ok", "message": "Root folder doesn't exist", "deleted_strm": 0, "deleted_nfo": 0, "removed_dirs": 0, "preserved_dirs": 0, "errors": 0}

        r = self._walk_and_cleanup_plugin_files(root_folder, logger)

        logger.info("")
        logger.info("=" * 60)
        logger.info("CLEANUP SUMMARY")
        logger.info("  Dirs scanned:    %d", r["scanned_dirs"])
        logger.info("  Dirs removed:    %d", r["removed_dirs"])
        logger.info("  Dirs preserved:  %d  (user-added files inside)", r["preserved_dirs"])
        logger.info("  .strm deleted:   %d", r["deleted_strm"])
        logger.info("  .nfo deleted:    %d", r["deleted_nfo"])
        logger.info("  Errors:          %d", r["errors"])
        logger.info("=" * 60)

        msg = f"Deleted {r['deleted_strm']} .strm + {r['deleted_nfo']} .nfo, removed {r['removed_dirs']} folders"
        if r["preserved_dirs"]:
            msg += f", preserved {r['preserved_dirs']} (user files)"
        return {"status": "ok", "message": msg, **r}

    def _cleanup_series(self, settings: Dict[str, Any], logger):
        """Delete plugin-generated .strm and .nfo files under the series root.

        Walks recursively so this works for both flat (Series/X/Season..) and
        nested (Series/Category/X/Season..) layouts. Empty folders (Season,
        series, category) are removed bottom-up. Folders with user-added
        files are preserved.
        """
        series_root = settings.get("series_root_folder", "/VODS/Series")

        logger.info("=" * 60)
        logger.info("VOD2MLIB v%s — cleanup_series", self.version)
        logger.info("Root: %s", series_root)
        logger.info("=" * 60)
        logger.info("")

        if not os.path.exists(series_root):
            logger.info("Series root doesn't exist. Nothing to clean up.")
            return {"status": "ok", "message": "Series root doesn't exist", "deleted_strm": 0, "deleted_nfo": 0, "removed_dirs": 0, "preserved_dirs": 0, "errors": 0}

        r = self._walk_and_cleanup_plugin_files(series_root, logger)

        logger.info("")
        logger.info("=" * 60)
        logger.info("CLEANUP SUMMARY")
        logger.info("  Dirs scanned:    %d", r["scanned_dirs"])
        logger.info("  Dirs removed:    %d", r["removed_dirs"])
        logger.info("  Dirs preserved:  %d  (user-added files inside)", r["preserved_dirs"])
        logger.info("  .strm deleted:   %d", r["deleted_strm"])
        logger.info("  .nfo deleted:    %d", r["deleted_nfo"])
        logger.info("  Errors:          %d", r["errors"])
        logger.info("=" * 60)

        msg = f"Deleted {r['deleted_strm']} .strm + {r['deleted_nfo']} .nfo, removed {r['removed_dirs']} folders"
        if r["preserved_dirs"]:
            msg += f", preserved {r['preserved_dirs']} (user files)"
        return {"status": "ok", "message": msg, **r}
    
    def _clean_title(self, title: str) -> str:
        """Remove language prefixes like 'EN - ', 'FR - ' from titles.

        Requires whitespace before the dash so real titles like 'AC-130' or
        'MI-5' are not stripped.
        """
        if not title:
            return title
        title = self._strip_provider_tags(title)
        return self._LANGUAGE_PREFIX_RE.sub('', title).strip()

    def _extract_language_prefix(self, raw_title: str):
        """Best-effort ISO 639-1 code for a provider language prefix on
        raw_title, or None if there isn't one / it isn't a real language.

        Tries two shapes, matching (not subbing) so the token about to be
        discarded can be captured before it's gone:
          1. `_LANGUAGE_PREFIX_RE` — the dash/pipe/bare-EN/bullet forms
             `_clean_title` strips (`EN - Title`, `EN| Title`, `▪NL▪ Title`).
          2. `_LEADING_DELIM_TAG_RE` — the bracket/paren form `_clean_nfo_title`
             strips (`(ES) Title`, `[EN] Title`), which is what most
             Lineuparr-style catalogues actually use. This regex strips ANY
             short leading tag, not just language codes, so its capture needs
             the same real-language filter as case 1.

        Deliberately returns None rather than guessing when the token isn't a
        recognised single language (e.g. MULTI, VO, VOSTFR, 4K, REC, or any
        2/3-letter token not in `_LANGUAGE_CODE_MAP`): a missing <language>
        tag is harmless, a wrong one actively misleads Jellyfin's
        metadata-language matching. v1.20.0 removed the old "any 2-letter
        token passes through as-is" fallback — it silently accepted junk like
        "NF" (Netflix) as if it were a real ISO code. `_LANGUAGE_CODE_MAP` now
        covers the full ISO 639-1 set plus common 3-letter variants, so a
        legitimate code was never relying on that fallback anyway.
        """
        if not raw_title:
            return None
        raw_title = self._strip_provider_tags(raw_title)
        token = None
        match = self._LANGUAGE_PREFIX_RE.match(raw_title)
        if match:
            token = next((g for g in match.groups() if g), None)
        if not token:
            match = self._LEADING_DELIM_TAG_RE.match(raw_title)
            if match:
                token = next((g for g in match.groups() if g), None)
        if not token:
            return None
        return self._language_for_token(token)

    def _language_filter_hint(self, kind):
        return (f"No {kind} matched Only these languages: their language wasn't found in the title "
                f"or category. Catalogue snapshot shows how your provider marks languages. Set "
                f"Titles with no language to Keep them, or filter by category instead.")

    def _language_for_token(self, token):
        """ISO code for a provider language token, or None."""
        token = (token or "").upper()
        if token in self._COUNTRY_LANGUAGE_TAGS:
            return self._COUNTRY_LANGUAGE_TAGS[token]
        if token in self._NON_LANGUAGE_TOKENS:
            return None
        return self._LANGUAGE_CODE_MAP.get(token)

    def _language_from_category(self, category):
        """ISO code for a category name: a leading tag ("EN | Action"), a
        trailing one ("Movies | EN"), or a language word ("ENGLISH MOVIES")."""
        if not category:
            return None
        code = self._extract_language_prefix(category)
        if code:
            return code
        match = self._CATEGORY_COLON_TAG_RE.match(category)
        if match:
            code = self._language_for_token(match.group(1))
            if code:
                return code
        match = self._CATEGORY_SUFFIX_RE.search(category)
        if match:
            code = self._language_for_token(match.group(1))
            if code:
                return code
        match = self._LANGUAGE_NAME_RE.search(category)
        return self._LANGUAGE_NAME_WORDS.get(match.group(1).lower()) if match else None

    def _detect_language(self, title, category=""):
        """(code, where) for the language filter: from the title's prefix,
        else from the category name. (None, None) when neither says."""
        code = self._extract_language_prefix(title or "")
        if code:
            return code, "title"
        code = self._language_from_category(category)
        if code:
            return code, "category"
        return None, None

    def _language_display_name(self, code: str) -> str:
        """Human-readable label for an ISO 639-1 code, for the filename
        suffix — falls back to the bare uppercased code (e.g. 'ID') for
        anything not in `_LANGUAGE_DISPLAY_NAMES`."""
        return self._LANGUAGE_DISPLAY_NAMES.get(code, code.upper())

    def _strip_trailing_year(self, title: str):
        """Strip a trailing ' (YYYY)' from a title.

        Returns (cleaned_title, year) where year is an int if found, else None.
        Used to avoid double-year folder names when the source title already
        contains the year.
        """
        if not title:
            return title or "", None
        match = self._TRAILING_YEAR_RE.search(title)
        if not match:
            return title, None
        return self._TRAILING_YEAR_RE.sub('', title).rstrip(), int(match.group(1))

    def _extract_clean_name_and_year(self, raw_name: str):
        """Aggressive folder-name cleanup for movies & series.

        Strips language prefix, truncates at the FIRST (YYYY) so trailing
        provider junk (cast names, duplicate years, etc.) is discarded, then
        strips quality / encoding tokens from the surviving prefix. Returns
        (clean_name, year) where year is an int if a (YYYY) was found.

        Examples:
            "Cool Hand Luke 4K (1967) PAUL NEWMAN (1967)" → ("Cool Hand Luke", 1967)
            "EN - The Matrix (1999)"                     → ("The Matrix", 1999)
            "Whiplash 1080p HEVC (2014)"                 → ("Whiplash", 2014)
            "Avatar"                                     → ("Avatar", None)

        Used by `_movie_target_paths` and `_series_target_folder`. The simpler
        `_clean_title` / `_strip_trailing_year` helpers stay as-is for NFO
        generation, which wants gentler handling.
        """
        if not raw_name:
            # Preserve the falsy type contract used by _clean_title:
            # "" stays "", None stays None. Callers always pre-coalesce
            # the upstream name field so None never reaches us in practice.
            return raw_name, None
        # Provider tags (#21, opt-in), then the language prefix.
        title = self._strip_provider_tags(raw_name)
        title = self._LANGUAGE_PREFIX_RE.sub('', title).strip()
        # Leading delimiter-wrapped tags the above regex doesn't catch — most
        # Lineuparr-style catalogues actually use this form: "(ES) Title",
        # "[EN] Title", not the dash/pipe form. Previously only
        # `_clean_nfo_title` handled this, so folder names for these titles
        # kept the literal "(ES) " prefix. Same guard `_clean_nfo_title` uses:
        # skip the strip if the title IS the tag ("[REC] 2" must not become "2").
        without_tags = self._LEADING_DELIM_TAG_RE.sub('', title).strip()
        if any(ch.isalpha() for ch in without_tags):
            title = without_tags
        # Truncate at the first (YYYY) — everything after is provider noise.
        match = self._FIRST_YEAR_RE.search(title)
        year = None
        if match:
            year = int(match.group(1))
            title = title[:match.start()]
        # Strip quality tokens, then any brackets they leave empty
        # ("The Covenant [4K]" -> "The Covenant"), and collapse whitespace.
        stripped = self._QUALITY_TOKEN_RE.sub('', title)
        if stripped != title:
            # A leading token can leave its separator behind:
            # "4K: Overdose" -> ": Overdose".
            stripped = stripped.lstrip(' -_:|')
        title = self._EMPTY_DELIM_RE.sub(' ', stripped)
        title = re.sub(r'\s+', ' ', title).strip()
        # Trim trailing punctuation left behind by token removal (e.g. "Title -").
        title = title.rstrip(' -_.,;:').strip()
        return title, year
    
    def _extract_genres(self, category_name: str) -> list:
        """Extract genre names from category name."""
        if not category_name:
            return []

        # Strip language prefix using the same regex as _clean_title to avoid
        # the AC-130-becomes-130 over-strip bug.
        genre_text = self._LANGUAGE_PREFIX_RE.sub('', category_name)

        # Remove (movie) or (series) suffix
        genre_text = re.sub(r'\s*\((movie|series)\)\s*$', '', genre_text, flags=re.IGNORECASE)
        
        # Split on common separators
        genres = re.split(r'[/&,]', genre_text)
        
        # Clean up each genre
        cleaned_genres = []
        for genre in genres:
            genre = genre.strip()
            # Capitalize first letter of each word
            genre = ' '.join(word.capitalize() for word in genre.split())
            if genre:
                cleaned_genres.append(genre)
        
        return cleaned_genres or ["Unknown"]

    def _split_genres_clean(self, s: str) -> list:
        """Split an already-clean genre string (e.g. from Series.genre / Movie.genre)
        on /&, and trim whitespace.

        Unlike _extract_genres, this preserves case — TMDB-grade values come
        in as 'Sci-Fi & Fantasy' / 'Action & Adventure', and re-capitalising
        would produce 'Sci-fi' which is wrong.
        """
        if not s:
            return []
        out = []
        for part in re.split(r'[/&,]', s):
            part = part.strip()
            if part:
                out.append(part)
        return out

    def _is_year_bucket_genre(self, g: str) -> bool:
        """Return True if g looks like a year-bucket category name
        ('2026 Movies', '1990s Series') rather than a real genre.

        Used by _resolve_genres to suppress useless category-derived genres
        when Movie.genre / Series.genre is empty. Real categorical genres
        like 'Action', 'Drama, Crime' are unaffected.
        """
        return bool(self._YEAR_BUCKET_GENRE_RE.match((g or "").strip()))

    def _resolve_genres(self, db_genre: str, category_name: str) -> list:
        """Prefer the DB genre (TMDB-grade) when populated; fall back to the
        M3U category-derived genre, with year-bucket noise filtered out.

        If the only category-derived genre would be a year-bucket like
        '2026 Movies', return an empty list — better to emit no <genre> tag
        than a misleading one. The TMDB id in the NFO lets media servers
        fetch a real genre from TMDB themselves.
        """
        db_clean = (db_genre or "").strip()
        if db_clean:
            return self._split_genres_clean(db_clean)
        candidates = self._extract_genres(category_name)
        return [g for g in candidates if not self._is_year_bucket_genre(g)]

    def _clean_nfo_title(self, raw_title: str, year=None) -> str:
        """Title for an NFO `<title>` element.

        NFO titles used to get only the language-prefix strip, so provider
        junk that folder names had cleaned away ("4K-A+ ...", quality tokens,
        a trailing bare year) survived into the element. Jellyfin treats a
        `<title>` in the NFO as authoritative and will not override it from
        TMDB, so that junk became the displayed title (reported by @matrix26).

        Deliberately gentler than `_extract_clean_name_and_year`, which is
        tuned for folder names: every step here is anchored to the start or
        end of the string. Interior surgery corrupts real names — checked
        against a live 3.4k-title catalogue, where the aggressive pass ate
        the "SD" out of "NTSF:SD:SUV::" and the trailing dot off "Chicago
        P.D." and "Marvel's Agents of S.H.I.E.L.D.".
        """
        if not raw_title:
            return raw_title
        title = self._strip_provider_tags(raw_title)
        title = self._LANGUAGE_PREFIX_RE.sub("", title).strip()
        title = self._PROVIDER_PLUS_TAG_RE.sub("", title).strip()
        # Leading delimiter-wrapped tags: "|EN| ", "[4K] ", "(MULTI) ".
        # Guarded so titles that ARE a bracketed tag survive — "[REC] 2"
        # would otherwise be reduced to "2".
        without_tags = self._LEADING_DELIM_TAG_RE.sub("", title).strip()
        if any(ch.isalpha() for ch in without_tags):
            title = without_tags
        title = self._LEADING_QUALITY_RE.sub("", title)
        detailed = self._TRAILING_QUALITY_RE.sub("", title).strip()
        if detailed and not self._DANGLING_TAIL_RE.search(detailed):
            title = detailed
        # Trailing "(YYYY)", possibly repeated: "A Costa Rican Wedding (2025) (2025)".
        prev = None
        while prev != title:
            prev = title
            title, _ = self._strip_trailing_year(title)
            title = title.strip()
        # A bare trailing year is only stripped when it matches the known
        # year — otherwise "Blade Runner 2049" and "Bali 2002" lose theirs.
        if year:
            title, _ = self._strip_redundant_trailing_year(title, year)
        # A stripped token can leave "[] Title" behind.
        title = self._EMPTY_DELIM_RE.sub(" ", title)
        title = re.sub(r"\s{2,}", " ", title).strip(" -_")
        return title or self._clean_title(raw_title)

    def _generate_tvshow_nfo(self, series, category_name: str, omit_title: bool = False, write_language: bool = False) -> str:
        """Generate tvshow.nfo XML content for a series."""
        raw_title = series.name or "Unknown"
        title = self._clean_nfo_title(raw_title, getattr(series, "year", None))
        title, title_year = self._strip_trailing_year(title)
        year = series.year or title_year or ""
        tmdb = self._tmdb_name(series, "tv")
        if tmdb:
            title, year = tmdb[0], tmdb[1] or year
        title = self._apply_title_tag(title)
        plot = series.description or ""
        rating = (getattr(series, "rating", "") or "").strip()
        tmdb_id = (getattr(series, "tmdb_id", "") or "").strip()
        imdb_id = (getattr(series, "imdb_id", "") or "").strip()
        language = self._extract_language_prefix(raw_title) if write_language else None

        genres = self._resolve_genres(getattr(series, "genre", ""), category_name)

        xml_lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>']
        xml_lines.append('<tvshow>')
        if not omit_title:
            xml_lines.append(f'    <title>{self._xml_escape(title)}</title>')

        if language:
            xml_lines.append(f'    <language>{self._xml_escape(language)}</language>')

        if year:
            xml_lines.append(f'    <year>{year}</year>')

        for genre in genres:
            xml_lines.append(f'    <genre>{self._xml_escape(genre)}</genre>')

        tag_value = self._title_tag_element()
        if tag_value:
            xml_lines.append(f'    <tag>{self._xml_escape(tag_value)}</tag>')

        if plot:
            xml_lines.append(f'    <plot>{self._xml_escape(plot)}</plot>')

        if rating:
            xml_lines.append(f'    <rating>{self._xml_escape(rating)}</rating>')

        if tmdb_id:
            xml_lines.append(f'    <tmdbid>{self._xml_escape(tmdb_id)}</tmdbid>')
            xml_lines.append(f'    <uniqueid type="tmdb" default="true">{self._xml_escape(tmdb_id)}</uniqueid>')

        if imdb_id:
            xml_lines.append(f'    <imdbid>{self._xml_escape(imdb_id)}</imdbid>')
            xml_lines.append(f'    <uniqueid type="imdb">{self._xml_escape(imdb_id)}</uniqueid>')

        # Emit poster URL when available so media servers can render artwork
        # without scraping TMDB themselves. Dispatcharr exposes the provider's
        # TMDB image via series.logo.url (typically image.tmdb.org/...).
        poster_url = self._logo_url(series)
        if poster_url:
            xml_lines.append(f'    <thumb aspect="poster">{self._xml_escape(poster_url)}</thumb>')

        xml_lines.append('</tvshow>')

        return '\n'.join(xml_lines)
    
    def _generate_episode_nfo(self, episode) -> str:
        """Generate episode.nfo XML content for an episode."""
        raw_title = episode.name or ""
        title = self._clean_nfo_title(raw_title) if raw_title else "Episode"
        title, _ = self._strip_trailing_year(title)
        season_num = episode.season_number or 0
        episode_num = episode.episode_number or 0
        plot = episode.description or ""
        rating = (getattr(episode, "rating", "") or "").strip()
        tmdb_id = (getattr(episode, "tmdb_id", "") or "").strip()
        imdb_id = (getattr(episode, "imdb_id", "") or "").strip()
        air_date = getattr(episode, "air_date", None)
        duration_secs = getattr(episode, "duration_secs", 0) or 0
        runtime_min = duration_secs // 60 if duration_secs > 0 else 0

        xml_lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>']
        xml_lines.append('<episodedetails>')
        xml_lines.append(f'    <title>{self._xml_escape(title)}</title>')
        xml_lines.append(f'    <season>{season_num}</season>')
        xml_lines.append(f'    <episode>{episode_num}</episode>')

        if plot:
            xml_lines.append(f'    <plot>{self._xml_escape(plot)}</plot>')

        if air_date:
            xml_lines.append(f'    <aired>{air_date}</aired>')

        if runtime_min:
            xml_lines.append(f'    <runtime>{runtime_min}</runtime>')

        if rating:
            xml_lines.append(f'    <rating>{self._xml_escape(rating)}</rating>')

        if tmdb_id:
            xml_lines.append(f'    <tmdbid>{self._xml_escape(tmdb_id)}</tmdbid>')
            xml_lines.append(f'    <uniqueid type="tmdb" default="true">{self._xml_escape(tmdb_id)}</uniqueid>')

        if imdb_id:
            xml_lines.append(f'    <imdbid>{self._xml_escape(imdb_id)}</imdbid>')
            xml_lines.append(f'    <uniqueid type="imdb">{self._xml_escape(imdb_id)}</uniqueid>')

        xml_lines.append('</episodedetails>')

        return '\n'.join(xml_lines)
    
    def _generate_nfo(self, movie, category_name: str, omit_title: bool = False, write_language: bool = False) -> str:
        """Generate NFO XML content for a movie."""
        raw_title = movie.name or "Unknown"
        title = self._clean_nfo_title(raw_title, getattr(movie, "year", None))
        title, title_year = self._strip_trailing_year(title)
        year = movie.year or title_year or ""
        tmdb = self._tmdb_name(movie, "movie")
        if tmdb:
            title, year = tmdb[0], tmdb[1] or year
        title = self._apply_title_tag(title)
        plot = movie.description or ""
        rating = (movie.rating or "").strip()
        tmdb_id = (movie.tmdb_id or "").strip()
        imdb_id = (movie.imdb_id or "").strip()
        language = self._extract_language_prefix(raw_title) if write_language else None

        genres = self._resolve_genres(getattr(movie, "genre", ""), category_name)

        # Build XML
        xml_lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>']
        xml_lines.append('<movie>')
        if not omit_title:
            xml_lines.append(f'    <title>{self._xml_escape(title)}</title>')

        if language:
            xml_lines.append(f'    <language>{self._xml_escape(language)}</language>')

        if year:
            xml_lines.append(f'    <year>{year}</year>')
        
        for genre in genres:
            xml_lines.append(f'    <genre>{self._xml_escape(genre)}</genre>')

        tag_value = self._title_tag_element()
        if tag_value:
            xml_lines.append(f'    <tag>{self._xml_escape(tag_value)}</tag>')
        
        if plot:
            xml_lines.append(f'    <plot>{self._xml_escape(plot)}</plot>')
        
        if rating:
            xml_lines.append(f'    <rating>{self._xml_escape(rating)}</rating>')

        if tmdb_id:
            xml_lines.append(f'    <tmdbid>{self._xml_escape(tmdb_id)}</tmdbid>')
            xml_lines.append(f'    <uniqueid type="tmdb" default="true">{self._xml_escape(tmdb_id)}</uniqueid>')

        if imdb_id:
            xml_lines.append(f'    <imdbid>{self._xml_escape(imdb_id)}</imdbid>')
            xml_lines.append(f'    <uniqueid type="imdb">{self._xml_escape(imdb_id)}</uniqueid>')

        # Emit poster URL when available (Dispatcharr's movie.logo.url is
        # typically a TMDB image URL). Saves the media server from doing a
        # second roundtrip to TMDB just for artwork.
        poster_url = self._logo_url(movie)
        if poster_url:
            xml_lines.append(f'    <thumb aspect="poster">{self._xml_escape(poster_url)}</thumb>')

        xml_lines.append('</movie>')

        return '\n'.join(xml_lines)

    def _logo_url(self, obj) -> str:
        """Best-effort extraction of an artwork URL from a Dispatcharr Movie /
        Series object. Returns '' if no usable URL is present.

        Dispatcharr's VOD models expose artwork via a `logo` FK to VODLogo,
        whose `.url` is typically a TMDB image URL like
        `https://image.tmdb.org/t/p/w600_and_h900_bestv2/<hash>.jpg`. We use
        getattr defensively so the helper survives schema changes (e.g. a
        future flat `logo_url` string field) and missing relations.
        """
        try:
            logo = getattr(obj, "logo", None)
            if logo is None:
                return ""
            url = getattr(logo, "url", None) or (logo if isinstance(logo, str) else "")
            return (url or "").strip()
        except Exception:
            return ""

    def _xml_escape(self, text: str) -> str:
        """Escape special XML characters."""
        if not text:
            return ""
        text = str(text)
        text = text.replace('&', '&amp;')
        text = text.replace('<', '&lt;')
        text = text.replace('>', '&gt;')
        text = text.replace('"', '&quot;')
        text = text.replace("'", '&apos;')
        return text
    
    def _existing_episode_basename(self, season_folder, episode_prefix, listings):
        """Basename (no extension) of a .strm already on disk for this episode,
        or None.

        Matches `<prefix>.strm` and `<prefix> - <title>.strm`, where prefix is
        `<series> - SxxEyy`, so a changed episode title reuses the existing
        file instead of adding a duplicate. If a library already holds several
        copies, the oldest wins, being the one the media server most likely
        has. `listings` caches each season folder's .strm files for the run.
        """
        entries = listings.get(season_folder)
        if entries is None:
            entries = []
            try:
                for name in os.listdir(season_folder):
                    if name.endswith(".strm"):
                        try:
                            mtime = os.stat(os.path.join(season_folder, name)).st_mtime
                        except OSError:
                            continue
                        entries.append((name[:-5], mtime))
            except OSError:
                pass
            listings[season_folder] = entries
        matches = [
            (mtime, base) for base, mtime in entries
            if base == episode_prefix or base.startswith(episode_prefix + " - ")
        ]
        if not matches:
            return None
        return min(matches)[1]

    def _sanitize_filename(self, name: str) -> str:
        """Sanitize filename by removing invalid characters."""
        if not name:
            return "Unknown"
        
        # Remove invalid characters for Windows/Linux filesystems
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', name)
        
        # Replace multiple spaces with single space
        name = re.sub(r'\s+', ' ', name)
        
        # Trim and limit length
        name = name.strip()[:self.MAX_FILENAME_LEN]
        
        # Remove trailing dots/spaces (Windows issue)
        name = name.rstrip('. ')

        return name or "Unknown"

    def _write_if_different_preserve_times(self, path: str, new_contents: str) -> bool:
        """Write a .strm only when its contents actually change, preserving the
        original mtime when updating an existing file.

        Returns True if the file was created or updated, False if it was left
        untouched.

        Why: since v1.13.0 the refresh paths rewrite every .strm so a changed
        Dispatcharr URL propagates. Rewriting bumps the mtime, and media
        servers key their "has this file changed?" check on mtime — so every
        nightly rescan made Emby/Jellyfin re-index the entire library even
        though not a byte differed. Skipping no-op writes fixes that (and makes
        a no-change rescan dramatically cheaper); restoring the original mtime
        covers the genuine-URL-change case, where the new URL still needs to be
        picked up but the media server has no reason to re-scan — players read
        the .strm at playback time, not from the index.

        Reported with a patch by @bruor (issue #11).
        """
        dir_path = os.path.dirname(path)
        if dir_path:
            os.makedirs(dir_path, exist_ok=True)

        if not os.path.exists(path):
            # Genuinely new file — a fresh mtime is correct here.
            with open(path, "w", encoding="utf-8") as f:
                f.write(new_contents)
            return True

        orig_mtime = os.stat(path).st_mtime

        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                current = f.read()
        except OSError:
            current = None

        # Tolerate trailing-whitespace differences so files written by older
        # versions (or hand-edited) don't count as changed.
        if current is not None and current.strip() == new_contents.strip():
            return False

        with open(path, "w", encoding="utf-8") as f:
            f.write(new_contents)
            f.flush()
            os.fsync(f.fileno())

        # Restore the original mtime so the media server doesn't re-index.
        os.utime(path, (os.stat(path).st_atime, orig_mtime))
        return True

    def _rescan_all(self, settings: Dict[str, Any], logger, rewrite_nfo: bool = False):
        """Combined scan + generate movies + generate series. Used by the cron schedule.

        Forces refresh-existing semantics ON for both movies and series so cron
        rescans (and manual Rescan All clicks) reliably pick up new content AND
        rewrite existing .strm files so URL changes propagate. Movies use an
        internal kwarg on _generate_movies; series uses the user-visible
        refresh_existing setting (which also enables new-episode discovery).
        Existing .nfo files are preserved either way.
        """
        logger.info("Combined rescan: scan + movies + series (refresh URLs forced ON)")
        if rewrite_nfo:
            logger.info("Rewriting NFO files that differ from current settings.")
        logger.info("")

        self._progress(0, "Counting the catalogue")
        scan = self._scan_all_vods(settings, logger)
        if scan.get("status") != "ok":
            return scan

        # The scheduled rescan is the external-library index's refresh (#13).
        for kind in ("movies", "series"):
            self._external_index(settings, kind, logger, rebuild=True)

        logger.info("")
        logger.info("=" * 60)
        logger.info("Rescan: movies  (refresh_urls=True)")
        logger.info("=" * 60)
        self._progress_span = (5, 45)
        movies = self._generate_movies(settings, logger, refresh_urls=True, rewrite_nfo=rewrite_nfo)

        logger.info("")
        logger.info("=" * 60)
        logger.info("Rescan: series  (refresh_existing=True)")
        logger.info("=" * 60)
        series_settings = {**settings, "refresh_existing": True, "_rewrite_nfo": rewrite_nfo}
        self._progress_span = (45, 100)
        series = self._generate_series(series_settings, logger)
        self._progress_span = (0, 100)
        self._progress(1, "Done")

        m = movies if isinstance(movies, dict) else {}
        s = series if isinstance(series, dict) else {}

        movie_strm = m.get("created_strm", 0)
        movie_refreshed = m.get("refreshed_strm", 0)
        movie_skipped = m.get("skipped", 0)
        ep_new = s.get("episodes_created", 0)
        ep_refreshed = s.get("episodes_refreshed", 0)
        sc_new = s.get("series_processed", 0)
        sc_uptodate = s.get("series_uptodate", 0)
        total_errors = m.get("errors", 0) + s.get("errors", 0)

        movie_extra = ""
        if movie_refreshed:
            movie_extra = f", {movie_refreshed} refreshed"
        elif movie_skipped:
            movie_extra = f" ({movie_skipped} on disk)"

        series_extra = ""
        if ep_refreshed:
            series_extra = f", {ep_refreshed} refreshed"
        if sc_uptodate:
            series_extra += f" ({sc_uptodate} up-to-date)"

        message = (
            f"Rescan complete. Movies: {movie_strm} new{movie_extra}. "
            f"Series: {ep_new} new episodes across {sc_new} series{series_extra}."
        )
        if total_errors:
            message += f" {total_errors} errors — see logs."

        return {
            "status": "ok",
            "message": message,
            "scan": scan,
            "movies": movies,
            "series": series,
        }

    def _validate_timezone(self, tz_str: str):
        """Validate an IANA timezone name.

        Returns (ok, error_message). Empty string is treated as 'use UTC'
        and is considered valid.
        """
        clean = (tz_str or "").strip()
        if not clean:
            return True, None
        try:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        except ImportError:
            return True, None  # pre-3.9 Python — trust the user
        try:
            ZoneInfo(clean)
            return True, None
        except (ZoneInfoNotFoundError, ValueError):
            return False, (
                f"Invalid timezone {clean!r}. Use an IANA name like "
                "'Europe/London', 'America/New_York', or 'UTC'. "
                "See https://en.wikipedia.org/wiki/List_of_tz_database_time_zones"
            )

    def _parse_cron(self, cron_expr: str):
        """Validate and split a 5-field cron expression. Returns tuple or raises ValueError."""
        if not cron_expr:
            raise ValueError("Cron expression is empty")
        parts = cron_expr.strip().split()
        if len(parts) != 5:
            raise ValueError(
                f"Cron expression must have 5 fields (minute hour dom month dow), got {len(parts)}: {cron_expr!r}"
            )
        return tuple(parts)

    def _valid_schedule_targets(self) -> set:
        """The action ids that are valid as scheduled targets.

        Derived from the schedule_target field's options so the source of
        truth is the manifest, not a hardcoded set.
        """
        for f in self.fields:
            if f.get("id") == "schedule_target":
                return {opt["value"] for opt in f.get("options", []) if opt.get("value")}
        return set()

    def _apply_schedule(self, settings: Dict[str, Any], logger):
        """Register or update a periodic auto-rescan task via django-celery-beat."""
        cron_expr = self._schedule_cron(settings)
        target = settings.get("schedule_target") or "rescan_all"
        tz_str = (settings.get("schedule_timezone") or "").strip() or "UTC"

        valid_targets = self._valid_schedule_targets()
        if target not in valid_targets:
            return {"status": "error", "message": f"Invalid schedule_target: {target}"}

        try:
            minute, hour, dom, month, dow = self._parse_cron(cron_expr)
        except ValueError as e:
            logger.error("Invalid cron expression: %s", e)
            return {"status": "error", "message": str(e)}

        ok_tz, tz_err = self._validate_timezone(tz_str)
        if not ok_tz:
            logger.error(tz_err)
            return {"status": "error", "message": tz_err}

        try:
            from django_celery_beat.models import PeriodicTask, CrontabSchedule
        except ImportError as e:
            logger.error("django-celery-beat is not installed: %s", e)
            logger.error("")
            logger.error("Fallback: add a host-side cron entry that POSTs to Dispatcharr's plugin")
            logger.error("action endpoint to trigger '%s' on plugin '%s'.", target, self.name)
            return {
                "status": "error",
                "message": "django-celery-beat not available. Use host cron to call the plugin action instead.",
            }

        import json
        schedule, _ = CrontabSchedule.objects.get_or_create(
            minute=minute,
            hour=hour,
            day_of_month=dom,
            month_of_year=month,
            day_of_week=dow,
            timezone=tz_str,
        )

        snapshot = {k: v for k, v in (settings or {}).items() if not k.startswith("schedule_")}

        task, created = PeriodicTask.objects.update_or_create(
            name=self.SCHEDULE_TASK_NAME,
            defaults={
                "crontab": schedule,
                "task": self.SCHEDULED_TASK_CELERY_NAME,
                "queue": "dvr",
                "kwargs": json.dumps({"action": target, "settings": snapshot}),
                "enabled": True,
                "description": f"Auto-rescan for {self.name} v{self.version}",
            },
        )

        verb = "Created" if created else "Updated"
        logger.info("%s schedule: %s @ '%s' (%s) → action '%s'", verb, self.SCHEDULE_TASK_NAME, cron_expr, tz_str, target)
        logger.info("Settings snapshot keys: %s", sorted(snapshot.keys()))
        logger.info("")
        logger.info("Note: click 'Save schedule' again after changing settings to refresh the snapshot.")

        warning = ""
        refresh_on = bool(snapshot.get("refresh_existing", False))
        if target == "generate_series" and not refresh_on:
            warning = (
                " ⚠️ 'Check existing series for new episodes' is OFF — cron will only ADD new series, "
                "not pick up new episodes for already-processed series. "
                "Turn it ON and re-Apply for true auto-rescans, or use target 'rescan_all' which forces it ON."
            )
            logger.warning(warning.strip())

        return {
            "status": "ok",
            "message": f"{verb} periodic task for cron '{cron_expr}' ({tz_str}) → {target}.{warning}",
            "created": created,
            "cron": cron_expr,
            "timezone": tz_str,
            "target": target,
            "refresh_existing_in_snapshot": refresh_on,
        }

    def _remove_schedule(self, settings: Dict[str, Any], logger):
        """Unregister the periodic auto-rescan task."""
        try:
            from django_celery_beat.models import PeriodicTask
        except ImportError:
            return {"status": "ok", "message": "django-celery-beat not installed; nothing to remove."}

        deleted, _ = PeriodicTask.objects.filter(name=self.SCHEDULE_TASK_NAME).delete()
        if deleted:
            logger.info("Removed periodic task '%s'", self.SCHEDULE_TASK_NAME)
        else:
            logger.info("No periodic task named '%s' was registered.", self.SCHEDULE_TASK_NAME)
        return {"status": "ok", "message": f"Removed {deleted} scheduled task(s).", "deleted": deleted}

    def _schedule_status(self, settings: Dict[str, Any], logger):
        """Show current schedule registration."""
        try:
            from django_celery_beat.models import PeriodicTask
        except ImportError:
            msg = "django-celery-beat is not installed — scheduling disabled."
            logger.info(msg)
            return {"status": "ok", "message": msg, "scheduled": False, "reason": "django-celery-beat not installed"}

        task = PeriodicTask.objects.filter(name=self.SCHEDULE_TASK_NAME).first()
        if not task:
            msg = "No schedule registered. Click 'Save schedule' to turn on the nightly rescan."
            logger.info(msg)
            return {"status": "ok", "message": msg, "scheduled": False}

        cron = task.crontab
        if cron:
            cron_str = f"{cron.minute} {cron.hour} {cron.day_of_month} {cron.month_of_year} {cron.day_of_week}"
            tz_str = str(cron.timezone) if cron.timezone else "UTC"
        else:
            cron_str = "<none>"
            tz_str = "<none>"
        last_run = str(task.last_run_at) if task.last_run_at else "never"
        state = "enabled" if task.enabled else "disabled"

        drifted = self._settings_drift_keys(task, settings)

        logger.info("Schedule: %s", task.name)
        logger.info("  Enabled:    %s", task.enabled)
        logger.info("  Cron:       %s", cron_str)
        logger.info("  Timezone:   %s", tz_str)
        logger.info("  Task:       %s", task.task)
        logger.info("  Kwargs:     %s", task.kwargs)
        logger.info("  Last run:   %s", last_run)
        logger.info("  Total runs: %s", task.total_run_count)
        if drifted:
            logger.warning(
                "  ⚠ Settings changed since the schedule was last saved: %s", ", ".join(drifted)
            )
            logger.warning(
                "    Cron is still running the OLD snapshot — click "
                "'Save schedule' to update it."
            )

        message = (
            f"Schedule {state} — cron '{cron_str}' ({tz_str}), "
            f"last run {last_run}, total runs {task.total_run_count}"
        )
        if drifted:
            message = (
                f"⚠ Settings changed since last Apply ({', '.join(drifted)}) — "
                f"click Save schedule to update the schedule. " + message
            )
        return {
            "status": "ok",
            "message": message,
            "scheduled": True,
            "enabled": task.enabled,
            "cron": cron_str,
            "timezone": tz_str,
            "task": task.task,
            "last_run_at": str(task.last_run_at) if task.last_run_at else None,
            "total_run_count": task.total_run_count,
            "settings_drifted": drifted,
        }

    def _settings_drift_keys(self, task, current_settings):
        """Return the list of setting keys whose live value differs from the
        snapshot stored in the PeriodicTask at the last Apply Schedule.

        Compared over the SNAPSHOT's keys only (intersection), so newly-added
        settings introduced by a plugin upgrade don't raise a false "changed"
        flag for users who never touched them. `schedule_`-prefixed keys are
        excluded — they're cron config, not part of the rescan snapshot.
        """
        import json
        try:
            stored = (json.loads(task.kwargs or "{}") or {}).get("settings") or {}
        except (ValueError, TypeError):
            return []
        current = {
            k: v for k, v in (current_settings or {}).items()
            if not k.startswith("schedule_")
        }
        return sorted(k for k in stored if stored.get(k) != current.get(k))

    def _schedule_test_fire(self, settings: Dict[str, Any], logger):
        """Enqueue the registered schedule's task on Celery, returning immediately.

        Mirrors what django-celery-beat does on a cron tick: send the task to
        the worker pool and let it run there. The HTTP request returns at once
        so nginx doesn't time out for long rescans. Verify completion via
        [SCHEDULE] Show status (last_run_at updates when the worker finishes).
        """
        try:
            from django_celery_beat.models import PeriodicTask
        except ImportError:
            return {"status": "error", "message": "django-celery-beat not installed."}

        task = PeriodicTask.objects.filter(name=self.SCHEDULE_TASK_NAME).first()
        if not task:
            return {"status": "error", "message": "No schedule registered. Click Apply first."}

        import json
        try:
            kwargs = json.loads(task.kwargs or "{}")
        except json.JSONDecodeError as e:
            return {"status": "error", "message": f"Stored task kwargs invalid JSON: {e}"}

        action = kwargs.get("action") or "rescan_all"
        snapshot_settings = kwargs.get("settings") or {}

        if action not in self._valid_schedule_targets():
            return {"status": "error", "message": f"Stored action '{action}' is not a valid target."}

        try:
            from celery import current_app
            async_result = current_app.send_task(
                self.SCHEDULED_TASK_CELERY_NAME,
                kwargs={"action": action, "settings": snapshot_settings},
                queue="dvr",
            )
        except Exception as e:
            logger.error("Failed to enqueue test fire: %s", e)
            return {"status": "error", "message": f"Failed to enqueue task on Celery: {e}"}

        logger.info("Test fire enqueued: action=%s task_id=%s", action, async_result.id)
        return {
            "status": "ok",
            "message": f"Test fire enqueued ({action}); task id {async_result.id}. Schedule status updates when the worker finishes (timestamp = completion time).",
            "fired_action": action,
            "task_id": async_result.id,
        }


def _vod2mlib_schedule_logger():
    """Logger for scheduled runs that actually reaches the container log.

    Dispatcharr starts its `dvr` Celery worker without `-l info`, so the
    worker drops INFO records from every logger it configures, and a plain
    named logger went nowhere at all. This one writes straight to the
    process's real stderr, which uwsgi forwards to `docker logs`. The handler
    is added once per worker process, since the task runs repeatedly in it.
    """
    import logging
    import sys
    logger = logging.getLogger("vod2mlib.schedule")
    if not any(getattr(h, "_vod2mlib", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.__stderr__)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        handler._vod2mlib = True
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _vod2mlib_run_scheduled(action="rescan_all", settings=None):
    """Body of the scheduled task: run the action, then stamp last_run_at.

    Bumping PeriodicTask.last_run_at on completion makes Schedule status
    reflect test runs (which bypass beat) and record completion rather than
    dispatch time.
    """
    logger = _vod2mlib_schedule_logger()
    result = Plugin().run(action, {}, {"logger": logger, "settings": settings or {}})
    try:
        from django.utils import timezone
        from django_celery_beat.models import PeriodicTask
        PeriodicTask.objects.filter(name=Plugin.SCHEDULE_TASK_NAME).update(
            last_run_at=timezone.now(),
        )
    except Exception as e:
        logger.warning("Failed to bump PeriodicTask.last_run_at: %s", e)
    return result


def _vod2mlib_scheduled_rescan(action="rescan_all", settings=None):
    """Celery entry point for the schedule.

    Dispatcharr re-imports this module whenever it reloads plugins, but a
    Celery worker keeps the first task registered under a name for its whole
    life. So the registered function hands off to the newest loaded copy of
    this module: after a plugin update, scheduled runs use the new code
    without restarting Dispatcharr.
    """
    import sys as _sys
    newest = getattr(_sys.modules.get(__name__), "_vod2mlib_run_scheduled", None)
    return (newest or _vod2mlib_run_scheduled)(action, settings)


def _vod2mlib_register_scheduled_task():
    """Register the scheduled task with Celery once per process. Registering
    again on every plugin reload made Celery log DuplicateTaskNameWarning
    each time, and the new registration was ignored anyway."""
    from celery import current_app, shared_task
    try:
        if Plugin.SCHEDULED_TASK_CELERY_NAME in current_app.tasks:
            return
    except Exception:
        pass
    shared_task(name=Plugin.SCHEDULED_TASK_CELERY_NAME)(_vod2mlib_scheduled_rescan)


try:
    _vod2mlib_register_scheduled_task()
except Exception as _celery_register_err:
    # Celery may not be importable in some environments. Log to stderr so the
    # cause is visible if the user wonders why scheduled rescans never run.
    import sys as _sys
    print(f"[vod2mlib] Celery task registration failed: {_celery_register_err}", file=_sys.stderr)
