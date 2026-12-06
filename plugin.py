"""
VOD to Media Library — Dispatcharr VOD .strm Generator Plugin
(slug: vod2mlib)
v1.0.0 (write-erase fork, based on upstream v1.18.1) — provider-tag stripping and TMDB naming (#21), NFO title tag
          (#19), removal of dropped titles (#16), external-library
          skip-list (#13), language features from PR #15 (#14).

MIT License
Copyright (c) 2025-2026 shedunraid (original author)
Copyright (c) 2026 R3XCHRIS (downstream maintainer, fork)
Upstream:   https://github.com/shedunraid/VOD2MLIB
This fork:  https://github.com/R3XCHRIS/VOD2MLIB
"""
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
    version = "1.0.0"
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
        r'4K|UHD|FHD|HD|SD|HDR(?:10\+?)?|HEVC|H\.?26[45]|x26[45]|'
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
            "id": "_about",
            "label": "About",
            "type": "info",
            "description": "Workflow:\n  1. Configure paths below.\n  2. Actions → Scan → see catalogue totals.\n  3. Actions → Generate Movies / Generate Series (start with Batch Size 10).\n  4. (Optional) Turn ON Refresh Existing Series, set cron, click Apply Schedule for nightly auto-rescan.\n\nDocs: https://github.com/R3XCHRIS/VOD2MLIB",
        },
        {
            "id": "_section_paths",
            "label": "[PATHS & HOSTS]",
            "type": "info",
            "description": "Where to write .strm files and how media servers reach Dispatcharr.",
        },
        {
            "id": "root_folder",
            "label": "Root Folder for Movies",
            "type": "string",
            "default": "/VODS/Movies",
            "help_text": "Path inside the Dispatcharr container where movie folders will be created."
        },
        {
            "id": "series_root_folder",
            "label": "Root Folder for Series",
            "type": "string",
            "default": "/VODS/Series",
            "help_text": "Path inside the Dispatcharr container where series folders will be created."
        },
        {
            "id": "dispatcharr_url",
            "label": "Dispatcharr URL (REQUIRED)",
            "type": "string",
            "default": "",
            "placeholder": "http://192.168.1.10:9191",
            "help_text": "Required. The externally-reachable URL of your Dispatcharr instance — this gets baked into every .strm file, so it must resolve from wherever your media server runs. localhost works ONLY if the media server is on the same host with shared network namespace; otherwise use a routable LAN IP/hostname. Don't forget to click Save."
        },
        {
            "id": "_section_movies",
            "label": "[MOVIES]",
            "type": "info",
            "description": "Settings for the Generate Movies action.",
        },
        {
            "id": "batch_size",
            "label": "Batch Size (Movies)",
            "type": "select",
            "default": "250",
            "options": [
                {"value": "10", "label": "10 movies"},
                {"value": "100", "label": "100 movies"},
                {"value": "200", "label": "200 movies"},
                {"value": "500", "label": "500 movies"},
                {"value": "1000", "label": "1000 movies"},
                {"value": "all", "label": "All movies"}
            ],
            "help_text": "Number of movies to process in this run"
        },
        {
            "id": "generate_nfo",
            "label": "Generate Movie NFO Files",
            "type": "boolean",
            "default": True,
            "help_text": "Create .nfo metadata files for movies"
        },
        {
            "id": "nfo_omit_title",
            "label": "Omit <title> from NFO files",
            "type": "boolean",
            "default": False,
            "help_text": "Leave the `<title>` element OUT of generated movie and tvshow NFO files. Jellyfin (and Emby) treat a `<title>` in the NFO as authoritative and will NOT override it from TMDB — so if your provider prefixes titles with tags like `4K-A+`, `EN-TOP` or `AMZ`, that junk becomes the displayed name. With this ON the plugin still writes the NFO (IDs, plot, genres, rating, poster) but omits the title, letting your media server take the clean title from TMDB via the `<tmdbid>` we already emit. OFF by default (unchanged behaviour). Note v1.18.0 also cleans provider junk out of the title, so try that first — this is the belt-and-braces option. Episode NFOs always keep their title (media servers match episodes by season/episode number)."
        },
        {
            "id": "nfo_write_language",
            "label": "Write detected language to NFO <language> tag",
            "type": "boolean",
            "default": False,
            "help_text": "When your provider prefixes titles with a language code (`ES - `, `FR| `, `▪NL▪ `, etc.), write that code into a `<language>` element in the movie/tvshow NFO instead of only stripping it for display. IMPORTANT — read before enabling: Jellyfin parses NFO `<language>` into `PreferredMetadataLanguage`, which controls which language it fetches TMDB metadata (title/plot) in for that item. It does NOT set the item's recognised audio/original language, does NOT add a language badge, and has no effect on audio-track selection — those come from probing the actual media stream, which a `.strm` proxy doesn't expose to the NFO. So this is genuinely useful for getting Spanish-dubbed releases their Spanish TMDB text, but it will not make Jellyfin 'know' the release's spoken language. Ambiguous tokens that aren't a single real language (`MULTI`, `VO`, `VOSTFR`, `DUAL`...) are skipped — no tag is written rather than guessing wrong. OFF by default (unchanged behaviour)."
        },
        {
            "id": "language_filename_suffix",
            "label": "Suffix filenames with detected language",
            "type": "boolean",
            "default": False,
            "help_text": "When a language prefix is detected on a title (same detection as 'Write detected language to NFO'), append it to the generated filename using Jellyfin's own 'Multiple Versions' bracket convention, e.g. `Amélie (2001) - [Spanish].strm` (movies) or `Show Name (2015) [Spanish]/` (series folder — Jellyfin has no per-file version-grouping for whole shows, so each language becomes its own folder/library entry instead). FIXES A REAL BUG: today, two different-language releases of the same title (e.g. `(ES) Amélie` and `(EN) Amélie`) clean down to the IDENTICAL folder+filename once the language prefix is stripped — the plugin's own 'already exists, skip' check then means only whichever language is scanned first ever gets written; the other is silently dropped, forever, on every run. This setting fixes that by making the two languages resolve to different paths. IMPORTANT — this does NOT reduce how often Jellyfin probes your streams or help with provider rate-limiting: Jellyfin unconditionally ffprobes a `.strm` target's URL whenever playback info is requested for that item (opening its detail page or pressing play), regardless of filename or library metadata settings (including 'local metadata only') — that override can't be turned off. The good news: this is NOT triggered by browsing the library grid or by routine scheduled library scans, only by actually opening/playing a title, so exposure scales with usage, not catalogue size. Either way, this setting doesn't change it. ⚠ MIGRATION: turning this ON only affects newly-detected-language titles going forward — it does not rename or remove already-written unsuffixed files, so previously-collided titles will only start showing their second language from this run onward; the survivor from the old collision keeps its old unsuffixed name alongside the new suffixed one. OFF by default (unchanged behaviour)."
        },
        {
            "id": "nest_movies_by_category",
            "label": "Nest Movies by Category",
            "type": "boolean",
            "default": False,
            "help_text": "Wrap each movie's folder inside a subfolder named by its M3U category. Useful when your provider organises movies by genre. Movies without a category go into a folder named 'Unassigned'. Same content with different categories (e.g. 4K vs HD) gets separate folders intentionally — turn ON Dedupe Movies Across Categories below to suppress this for genre-overlap cases."
        },
        {
            "id": "dedupe_movies_across_categories",
            "label": "Dedupe Movies Across Categories",
            "type": "boolean",
            "default": False,
            "help_text": "When `Nest Movies by Category` is ON and a movie is tagged with multiple categories upstream (e.g. 'Action' AND 'Sci-Fi'), write the `.strm` under the first category only (alphabetical by category name) instead of duplicating across all of them. No effect when `Nest Movies by Category` is OFF — in that case multi-category movies already resolve to the same folder. Use this when you want one folder per movie regardless of provider tagging; your media server's genre tags still reflect every category via the NFO. ⚠ MIGRATION: changing this on an already-generated library does NOT remove the old duplicate folders — it just stops creating new ones. To clean up existing duplicates, run `[⚠ DANGER] Clean up Movies` once, then re-generate."
        },
        {
            "id": "append_tmdb_id_to_folder",
            "label": "Append TMDB ID to folder names",
            "type": "boolean",
            "default": False,
            "help_text": "Append a TMDB id tag to every Movies and Series folder name when a TMDB ID is known — e.g. `Cool Hand Luke (1967) {tmdb-378}/`. Media servers honour this as a forced exact match, which is the safest defence against name collisions and bad metadata scrapes. Pick the convention your server expects with `TMDB Folder Tag Format` below. ⚠ MIGRATION: the plugin does NOT rename existing folders in place — turning this on (or off) for an already-generated library writes the new folder names ALONGSIDE the old ones, creating duplicates. To switch cleanly, run `[⚠ DANGER] Clean up Movies` / `Series` first, then re-generate; or accept the duplicates until the old folders age out."
        },
        {
            "id": "tmdb_tag_format",
            "label": "TMDB Folder Tag Format",
            "type": "select",
            "default": "plex",
            "options": [
                {"value": "plex", "label": "Plex / ChannelsDVR — {tmdb-123}"},
                {"value": "jellyfin", "label": "Jellyfin / Emby — [tmdbid-123]"}
            ],
            "help_text": "Which convention to use for the TMDB folder tag — media servers disagree, and each ignores the other's format. `Plex / ChannelsDVR` writes `Cool Hand Luke (1967) {tmdb-378}`; `Jellyfin / Emby` writes `Cool Hand Luke (1967) [tmdbid-378]`. Only has an effect when `Append TMDB ID to folder names` is ON. Defaults to Plex for backwards compatibility with libraries generated before v1.16.1 — if you use Jellyfin or Emby, switch this to `jellyfin` or the tag is silently ignored by your server. ⚠ MIGRATION: changing the format renames every folder, and the plugin does NOT rename in place — the new names are written ALONGSIDE the old ones. Run `[⚠ DANGER] Clean up Movies` / `Series` first, then re-generate."
        },
        {
            "id": "omit_stream_id",
            "label": "Don't pin .strm files to a specific provider stream",
            "type": "boolean",
            "default": False,
            "help_text": "When ON, .strm URLs omit ?stream_id=, so Dispatcharr's VOD proxy resolves and fails over across every account carrying the title instead of being locked to the one relation this plugin happened to pick. Requires a patched Dispatcharr with VOD failover support (PR #1398). When OFF (default), the .strm is pinned to this plugin's selected relation, matching original behavior."
        },
        {
            "id": "category_filter",
            "label": "Category Filter (include only)",
            "type": "string",
            "default": "",
            "help_text": "Only generate content whose M3U CATEGORY name STARTS WITH one of these comma-separated prefixes — e.g. `[EN],[FR]` or `EN`. Case-insensitive. Leave empty to generate all (active) content. Ideal for large multi-language catalogues where you only want one or two languages: it filters at the database-query level, so unwanted folders are never created (no generate-then-clean-up waste). Applies to BOTH Movies and Series. When a filter is set, content with no category — or a category that doesn't match — is skipped. ⚠ This matches the CATEGORY name, NOT the movie/series title — many providers put a language tag in the title (`|EN| The Matrix`) while the category is something else entirely (`FOR ADULTS`). Run `[LIBRARY] Catalogue snapshot` to print your real category names and see exactly which ones your filter matches."
        },
        {
            "id": "category_exclude",
            "label": "Category Exclude (block list)",
            "type": "string",
            "default": "",
            "help_text": "Skip content whose M3U CATEGORY name starts with any of these comma-separated prefixes — e.g. `FOR ADULTS,XXX`. Case-insensitive. Applied AFTER the include filter, so you can use both together. This is usually what you want for 'everything EXCEPT adult content': leave `Category Filter` empty and put the unwanted categories here, rather than trying to list every category you do want. Content with no category is never excluded. Run `[LIBRARY] Catalogue snapshot` to see your exact category names. ⚠ Already-generated folders are not removed when you add an exclude — run `[⚠ DANGER] Clean up` once, then re-generate."
        },
        {
            "id": "_section_naming",
            "label": "[NAMING]",
            "type": "info",
            "description": "How folder, file and NFO titles are written. Applies to Movies and Series.",
        },
        {
            "id": "strip_provider_tags",
            "label": "Strip provider tags from titles",
            "type": "boolean",
            "default": False,
            "help_text": "Remove provider inventory/source tags that lead a title, such as `-TOP - `, `4K-TOP - `, `-AMZ - `, `-D+ - ` and `SHWT - `, from folder names, file names and NFO titles. Language prefixes (`EN - `) and quality tokens were already stripped; these were not, and they stop Plex and Channels DVR matching artwork. ⚠ MIGRATION: affected titles get a new folder name, and the plugin does not rename in place. Turn on `Remove titles the provider dropped` (or run `[⚠ DANGER] Clean up` once) so the old folders go away."
        },
        {
            "id": "title_strip_prefixes",
            "label": "Extra title prefixes to strip",
            "type": "string",
            "default": "",
            "placeholder": "-XYZ - , VIP| , re:\\s*\\[MULTI\\]$",
            "help_text": "Your own provider tags to remove, comma-separated. A plain entry is removed from the START of a title and is case-sensitive, so `TOP` will not touch `Top Gun`; any spaces, dashes or pipes after it go too. Start an entry with `re:` to give a regular expression that is removed wherever it matches, including mid-title in episode names, e.g. `re:\\s*\\[MULTI\\]$`. Works with or without `Strip provider tags from titles`. Same migration note as that setting."
        },
        {
            "id": "name_from_tmdb",
            "label": "Name folders from TMDB",
            "type": "boolean",
            "default": False,
            "help_text": "When a title has a TMDB ID, name its folder, files and NFO title from TMDB's official title and year instead of the provider's name. This fixes titles no amount of tag stripping can, like `Langer (2025)` being matched to the wrong show. Needs `TMDB API key` below. Each ID is looked up once and cached in a hidden `.vod2mlib` folder in your Movies/Series root; titles without a TMDB ID, or that TMDB doesn't know, keep the provider name. ⚠ MIGRATION: renames affected folders. Turn on `Remove titles the provider dropped` so the old ones go away."
        },
        {
            "id": "tmdb_api_key",
            "label": "TMDB API key",
            "type": "string",
            "default": "",
            "help_text": "Your free TMDB API key (v3 key) or API Read Access Token, from themoviedb.org → Settings → API. Only used by `Name folders from TMDB`."
        },
        {
            "id": "tmdb_language",
            "label": "TMDB title language",
            "type": "string",
            "default": "en-US",
            "help_text": "Which language TMDB titles are returned in, e.g. `en-US`, `es-ES`, `de-DE`. Only used by `Name folders from TMDB`."
        },
        {
            "id": "title_tag",
            "label": "Add tag to NFO titles",
            "type": "string",
            "default": "",
            "placeholder": "[VOD]",
            "help_text": "Text added to every movie and series title in the NFO files, e.g. `[VOD]`, so your player shows which titles are streamed rather than local. The same text, without brackets, is also written as an NFO `<tag>`, which Kodi, Jellyfin and Emby can filter on. Folder names are not changed, so metadata matching is unaffected. Existing NFO files are not rewritten; run `[LIBRARY] Rewrite NFO files` once after changing this."
        },
        {
            "id": "title_tag_position",
            "label": "Tag position",
            "type": "select",
            "default": "suffix",
            "options": [
                {"value": "suffix", "label": "After the title — The Matrix [VOD]"},
                {"value": "prefix", "label": "Before the title — [VOD] The Matrix"}
            ],
            "help_text": "Where `Add tag to NFO titles` puts the tag."
        },
        {
            "id": "_section_language",
            "label": "[LANGUAGE]",
            "type": "info",
            "description": "Filter and organise by the language detected in the TITLE, not the M3U category (see Category Filter/Exclude above for that). Applies to both Movies and Series. See README for details.",
        },
        {
            "id": "language_filter",
            "label": "Language Sync Filter (include only)",
            "type": "string",
            "default": "",
            "help_text": "Only generate content whose detected title language matches one of these comma-separated ISO codes — e.g. `es,en`. Case-insensitive. Leave empty to sync all languages. Titles with no detected language are excluded once this is set. See README for details."
        },
        {
            "id": "nest_movies_by_language",
            "label": "Nest Movies by Detected Language",
            "type": "boolean",
            "default": False,
            "help_text": "Wrap each movie's folder inside a subfolder named by its detected language, e.g. `Movies/Spanish/Amélie (2001)/`. Movies with no detected language go into `Unknown Language/`. Combines with Nest Movies by Category if both are ON. Off by default."
        },
        {
            "id": "_section_series",
            "label": "[SERIES]",
            "type": "info",
            "description": "Settings for the Generate Series action.",
        },
        {
            "id": "series_batch_size",
            "label": "Batch Size (Series)",
            "type": "select",
            "default": "10",
            "options": [
                {"value": "1", "label": "1 series (testing)"},
                {"value": "5", "label": "5 series"},
                {"value": "10", "label": "10 series"},
                {"value": "25", "label": "25 series"},
                {"value": "50", "label": "50 series"},
                {"value": "100", "label": "100 series"},
                {"value": "250", "label": "250 series"},
                {"value": "all", "label": "All series (may time out — use the schedule)"}
            ],
            "help_text": "Series to process per click (episodes are auto-fetched for each, so series are much slower than movies). ⚠ This button runs synchronously and your reverse proxy will usually cut it off after ~60s with a 504 — the run keeps going server-side, but you lose the result. For a big catalogue don't use 'All' here: set the cron to 'Full rescan' and click [SCHEDULE] Apply / Update. Scheduled runs execute on the Celery worker with no HTTP timeout."
        },
        {
            "id": "generate_series_nfo",
            "label": "Generate Series NFO Files",
            "type": "boolean",
            "default": True,
            "help_text": "Create .nfo metadata files for series and episodes"
        },
        {
            "id": "refresh_existing",
            "label": "Refresh Existing Series (rescan-friendly)",
            "type": "boolean",
            "default": False,
            "help_text": "Re-evaluate series that already have folders, picking up new episodes added upstream AND rewriting existing episode .strm files so they pick up the current Dispatcharr URL. .nfo files (including tvshow.nfo) are only written when missing, so your edits are preserved. Turn ON for cron rescans."
        },
        {
            "id": "nest_series_by_category",
            "label": "Nest Series by Category",
            "type": "boolean",
            "default": False,
            "help_text": "Wrap each series' folder inside a subfolder named by its M3U category. Useful when your provider organises series by genre. Series without a category go into a folder named 'Unassigned'. Same content with different categories gets separate folders intentionally — turn ON Dedupe Series Across Categories below to suppress this for genre-overlap cases."
        },
        {
            "id": "dedupe_series_across_categories",
            "label": "Dedupe Series Across Categories",
            "type": "boolean",
            "default": False,
            "help_text": "When `Nest Series by Category` is ON and a series is tagged with multiple categories upstream, write the series folder + episodes under the first category only (alphabetical by category name) instead of duplicating across all of them. No effect when `Nest Series by Category` is OFF. ⚠ MIGRATION: changing this on an already-generated library does NOT remove the old duplicate folders — run `[⚠ DANGER] Clean up Series` once, then re-generate, to clean them up."
        },
        {
            "id": "nest_series_by_language",
            "label": "Nest Series by Detected Language",
            "type": "boolean",
            "default": False,
            "help_text": "Wrap each series' folder inside a subfolder named by its detected language, e.g. `Series/Spanish/Show Name (2015)/`. Series with no detected language go into `Unknown Language/`. Combines with Nest Series by Category if both are ON. Off by default."
        },
        {
            "id": "_section_maintenance",
            "label": "[LIBRARY MAINTENANCE]",
            "type": "info",
            "description": "Keep the generated library in step with your provider and your other libraries.",
        },
        {
            "id": "prune_removed",
            "label": "Remove titles the provider dropped",
            "type": "boolean",
            "default": False,
            "help_text": "After a run that walked the whole catalogue, delete the .strm and .nfo files of movies, series and episodes that are no longer in it: removed by your provider, now excluded by a filter, owned by an external library, or left behind under an old folder name after a naming setting changed. Folders left empty are removed; folders holding your own files are kept. Only runs when nothing was cut short by a batch limit, so set Batch Size to All or use the scheduled Full rescan with batch sizes of All. As a safety net it refuses to delete more than half a library in one go (a provider outage looks the same as everything being removed); the log says so, and `[⚠ DANGER] Clean up` is the tool for that case. OFF by default."
        },
        {
            "id": "external_movie_libraries",
            "label": "External movie libraries (skip these titles)",
            "type": "string",
            "default": "",
            "placeholder": "/media/movies, /media/4k-movies",
            "help_text": "Paths inside the Dispatcharr container of movie libraries you already own, comma-separated (mount them read-only). Movies found there by TMDB ID, or IMDb ID as a fallback, are not generated, and files the plugin made for them earlier are deleted from YOUR VOD folder only. IDs are read from NFO files (`<uniqueid>`, `<tmdbid>`, `<imdbid>`, `<imdb_id>`) and from `{tmdb-123}` / `[tmdbid-123]` / `{imdb-tt123}` tags in folder and file names. Nothing in these paths is ever written or deleted. The index is rebuilt by `[LIBRARY] Scan external libraries` and at the start of every Full rescan; Generate uses the last saved index."
        },
        {
            "id": "external_series_libraries",
            "label": "External series libraries (skip these titles)",
            "type": "string",
            "default": "",
            "placeholder": "/media/tv",
            "help_text": "As above, for TV. IDs come from each show's `tvshow.nfo` and from tags in folder names. A matching series is skipped whole: no episodes are generated, and its existing VOD folder is removed."
        },
        {
            "id": "_section_schedule",
            "label": "[AUTO-RESCAN SCHEDULE]",
            "type": "info",
            "description": "Configure the cron job. Click Apply in the Actions tab to register or update.",
        },
        {
            "id": "schedule_cron",
            "label": "Auto-Rescan Schedule (cron)",
            "type": "string",
            "default": "0 3 * * *",
            "help_text": "Standard 5-field cron: 'minute hour day-of-month month day-of-week'. Default '0 3 * * *' = every day at 03:00. Used by 'Apply Schedule'."
        },
        {
            "id": "schedule_timezone",
            "label": "Schedule Timezone",
            "type": "string",
            "default": "",
            "placeholder": "Europe/London",
            "help_text": "IANA timezone name the cron expression is interpreted in (e.g. 'Europe/London', 'America/New_York', 'Australia/Sydney'). Leave empty to use UTC. Affects when the cron fires — '0 3 * * *' in 'Europe/London' means 03:00 London time year-round (handling BST automatically), not 03:00 UTC."
        },
        {
            "id": "schedule_target",
            "label": "Scheduled Action",
            "type": "select",
            "default": "rescan_all",
            "options": [
                {"value": "scan_all_vods", "label": "Scan only (totals)"},
                {"value": "generate_movies", "label": "Movies only"},
                {"value": "generate_series", "label": "Series only"},
                {"value": "rescan_all", "label": "Full rescan (movies + series)"}
            ],
            "help_text": "Which action the scheduler should run on each tick."
        }
    ]

    actions = [
        {
            "id": "scan_all_vods",
            "label": "[LIBRARY] Catalogue snapshot",
            "description": "Count unique Movies and Series in the Dispatcharr database. Read-only.",
            "button_label": "Scan",
            "button_variant": "outline",
            "button_color": "blue",
        },
        {
            "id": "generate_movies",
            "label": "[GENERATE] Movies",
            "description": "Process movies per Batch Size. Existing .strm files are skipped.",
            "button_label": "Generate",
            "button_variant": "filled",
            "button_color": "green",
        },
        {
            "id": "generate_series",
            "label": "[GENERATE] Series",
            "description": "Create episode .strm files. See 'Refresh Existing Series' setting.",
            "button_label": "Generate",
            "button_variant": "filled",
            "button_color": "green",
        },
        {
            "id": "rescan_all",
            "label": "[GENERATE] Full rescan",
            "description": "Rescan then force regenerate Movies + Series.",
            "button_label": "Rescan all",
            "button_variant": "filled",
            "button_color": "teal",
            "confirm": {
                "required": True,
                "title": "Run full rescan now?",
                "message": "Full rescan walks every Movie and every Series, re-fetching episode lists from the M3U source and writing any missing files. On large catalogues this can take many minutes. The cron schedule already runs this action nightly — only click here for an immediate refresh.",
            },
        },
        {
            "id": "rewrite_nfos",
            "label": "[LIBRARY] Rewrite NFO files",
            "description": "Full rescan that also rewrites existing .nfo files with current settings.",
            "button_label": "Rewrite NFOs",
            "button_variant": "outline",
            "button_color": "orange",
            "confirm": {
                "required": True,
                "title": "Rewrite every NFO file?",
                "message": "Runs a full rescan and rewrites each .nfo the plugin manages whose content differs from what current settings produce: title cleanup, TMDB names, title tag, language. Hand edits to those .nfo files are lost. .strm files are refreshed as in a normal rescan.",
            },
        },
        {
            "id": "scan_external_libraries",
            "label": "[LIBRARY] Scan external libraries",
            "description": "Index TMDB/IMDb IDs in your external libraries so Generate skips them. Read-only.",
            "button_label": "Scan",
            "button_variant": "outline",
            "button_color": "blue",
        },
        {
            "id": "schedule_status",
            "label": "[SCHEDULE] Show status",
            "description": "Show registered cron, last run, and total runs.",
            "button_label": "Status",
            "button_variant": "outline",
            "button_color": "blue",
        },
        {
            "id": "schedule_test_fire",
            "label": "[SCHEDULE] Test fire now",
            "description": "Fire the scheduled task immediately. Verifies the cron pipeline.",
            "button_label": "Test fire",
            "button_variant": "outline",
            "button_color": "blue",
            "confirm": {
                "required": True,
                "title": "Fire scheduled task now?",
                "message": "Runs the same action the cron will fire (with the snapshotted settings) right now. Useful to verify the pipeline works. May take many minutes depending on the action.",
            },
        },
        {
            "id": "apply_schedule",
            "label": "[SCHEDULE] Apply / Update",
            "description": "Register or update the cron task. Re-click after changing any setting.",
            "button_label": "Apply",
            "button_variant": "outline",
            "button_color": "blue",
        },
        {
            "id": "remove_schedule",
            "label": "[SCHEDULE] Unschedule",
            "description": "Remove the periodic auto-rescan task.",
            "button_label": "Remove",
            "button_variant": "outline",
            "button_color": "orange",
            "confirm": {
                "required": True,
                "title": "Remove auto-rescan schedule?",
                "message": "This unregisters the periodic task. You can re-create it any time with Apply.",
            },
        },
        {
            "id": "cleanup_movies",
            "label": "[⚠ DANGER] Clean up Movies",
            "description": "Delete plugin .strm/.nfo from Movies root. User files preserved.",
            "button_label": "Clean up",
            "button_variant": "filled",
            "button_color": "red",
            "confirm": {
                "required": True,
                "title": "Delete generated movie files?",
                "message": "This deletes every .strm and .nfo file this plugin created under your Movies root. User-added files (subtitles, posters, custom .nfo) in those folders are preserved. Continue?",
            },
        },
        {
            "id": "cleanup_series",
            "label": "[⚠ DANGER] Clean up Series",
            "description": "Delete plugin .strm/.nfo from Series root. User files preserved.",
            "button_label": "Clean up",
            "button_variant": "filled",
            "button_color": "red",
            "confirm": {
                "required": True,
                "title": "Delete generated series files?",
                "message": "This deletes every .strm and .nfo file this plugin created under your Series root. User-added files in those folders are preserved. Continue?",
            },
        },
    ]
    
    def run(self, action: str, params: dict, context: dict):
        """Execute plugin action."""
        logger = context.get("logger")
        settings = context.get("settings", {})
        
        logger.info("=" * 60)
        logger.info("VOD .strm Generator v%s", self.version)
        logger.info("Action: %s", action)
        logger.info("=" * 60)

        if action in self._NAMING_ACTIONS:
            self._configure_run(settings, logger)
        try:
            return self._dispatch(action, settings, logger)
        finally:
            if self._tmdb is not None:
                self._tmdb.save()
                if self._tmdb.requests:
                    logger.info("TMDB lookups this run: %d (cached for next time)", self._tmdb.requests)

    # Actions that write names; only these need the naming config (and the
    # TMDB cache) set up.
    _NAMING_ACTIONS = {"generate_movies", "generate_series", "rescan_all", "rewrite_nfos"}

    def _dispatch(self, action, settings, logger):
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

            # Category breakdown — the exact names to type into Category Filter
            # / Category Exclude. People guess at names their provider shows in
            # titles rather than the category the DB actually stores (#8), so
            # print them, and mark which ones the current filter matches.
            cat_filter_prefixes = self._parse_category_filter(settings.get("category_filter"))
            cat_exclude_prefixes = self._parse_category_filter(settings.get("category_exclude"))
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
                logger.info("CATEGORIES (%d) — use these names in Category Filter / Exclude:", len(counts))
                if cat_filter_prefixes or cat_exclude_prefixes:
                    logger.info("  ✓ = included by your filter   ✗ = dropped by your exclude")
                ordered = sorted(counts.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))
                shown = 0
                matched = 0
                for name, (mv, sr) in ordered:
                    included = (
                        self._matches_category_prefixes(name, cat_filter_prefixes)
                        if cat_filter_prefixes else True
                    )
                    if included and self._matches_category_prefixes(name, cat_exclude_prefixes):
                        included = False
                    if included:
                        matched += 1
                    if shown < self.SCAN_CATEGORY_LIMIT:
                        mark = " " if not (cat_filter_prefixes or cat_exclude_prefixes) else ("✓" if included else "✗")
                        logger.info("  %s %6d  %r", mark, mv + sr, name if name else "(no category)")
                        shown += 1
                if len(ordered) > shown:
                    logger.info("     ... and %d more", len(ordered) - shown)
                if cat_filter_prefixes or cat_exclude_prefixes:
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

            return {
                "status": "ok",
                "message": message,
                "movies": active_movie,
                "series": active_series,
                "movies_orphaned": orphan_movie,
                "series_orphaned": orphan_series,
            }
        except Exception as e:
            logger.error("Scan failed: %s", e)
            return {"status": "error", "message": f"Scan error: {e}"}
    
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
                    "`Name folders from TMDB` is ON but `TMDB API key` is empty — "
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
        """Split the comma-separated language-filter setting into a clean,
        lower-cased list of ISO codes (or bare tokens) — e.g. `"ES, en"` ->
        `["es", "en"]`. Pure/testable, mirrors `_parse_category_filter`."""
        return [code.strip().lower() for code in (language_filter or "").split(",") if code.strip()]

    def _matches_language_filter(self, lang_code, allowed_codes) -> bool:
        """True when `lang_code` (the result of `_extract_language_prefix`,
        already a lower-cased ISO code or None) is in `allowed_codes`.

        Empty `allowed_codes` means no filter is set — everything matches.
        When a filter IS set, a title with NO detected language prefix does
        NOT match (same "uncategorised is excluded by an include filter"
        convention as `_matches_category_prefixes`/`category_filter`)."""
        if not allowed_codes:
            return True
        if not lang_code:
            return False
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
        nfo_omit_title = bool(settings.get("nfo_omit_title", False))
        nfo_write_language = bool(settings.get("nfo_write_language", False))
        language_filename_suffix = bool(settings.get("language_filename_suffix", False))
        nest_by_lang = bool(settings.get("nest_movies_by_language", False))
        language_filter = (settings.get("language_filter") or "").strip()
        language_filter_codes = self._parse_language_filter(language_filter)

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
                if category_filter or category_exclude:
                    msg = (
                        "No movies matched your Category Filter/Exclude — nothing generated. "
                        "Run '[LIBRARY] Catalogue snapshot' to see the real category names "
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

        try:
            os.makedirs(root_folder, exist_ok=True)
        except OSError as e:
            return {"status": "error", "message": f"Folder creation error: {e}"}

        created_strm = 0
        refreshed_strm = 0
        unchanged_strm = 0
        missing_tmdb_id = 0
        created_nfo = 0
        skipped = 0
        deduped = 0
        lang_filtered = 0
        errors = 0
        scanned = 0
        rewritten_nfo = 0
        external_skipped = 0
        external_removed = 0
        walk_complete = True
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
            movie = relation.movie
            if seen_movie_uuids is not None:
                if movie.uuid in seen_movie_uuids:
                    # Same movie already written under an earlier-alphabetical
                    # category. Skip — counts under `deduped` not `skipped`.
                    deduped += 1
                    continue
                seen_movie_uuids.add(movie.uuid)
            if language_filter_codes:
                detected_lang = self._extract_language_prefix(movie.name or "")
                if not self._matches_language_filter(detected_lang, language_filter_codes):
                    lang_filtered += 1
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
            verb = "refreshed" if is_existing else "created"
            if log_this:
                logger.info("")
                logger.info("[%d %s / %d scanned] %s (%s)", written + 1, verb, scanned, movie_name, year or "—")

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
            except OSError as e:
                logger.error("  ✗ %s: %s", movie_name, e)
                errors += 1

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
        nfo_omit_title = bool(settings.get("nfo_omit_title", False))
        nfo_write_language = bool(settings.get("nfo_write_language", False))
        language_filename_suffix = bool(settings.get("language_filename_suffix", False))
        nest_by_lang = bool(settings.get("nest_series_by_language", False))
        language_filter = (settings.get("language_filter") or "").strip()
        language_filter_codes = self._parse_language_filter(language_filter)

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
                if category_filter or category_exclude:
                    msg = (
                        "No series matched your Category Filter/Exclude — nothing generated. "
                        "Run '[LIBRARY] Catalogue snapshot' to see the real category names "
                        "(the filter matches the CATEGORY name, not the series title)."
                    )
                    logger.warning(msg)
                    return {"status": "ok", "message": msg, "filtered_out": True}
                return {"status": "ok", "message": "No series found"}
        except Exception as e:
            logger.error("Query failed: %s", e)
            return {"status": "error", "message": f"Database error: {e}"}

        try:
            os.makedirs(series_root, exist_ok=True)
        except OSError as e:
            return {"status": "error", "message": f"Folder creation error: {e}"}

        if refresh_existing:
            logger.info("Refresh-existing mode: scanning all series for new episodes...")
        else:
            logger.info("Filtering already-processed series...")
        to_process = []
        scanned = 0
        deduped = 0
        lang_filtered = 0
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
            if seen_series_uuids is not None:
                if series_rel.series.uuid in seen_series_uuids:
                    # Same series tagged under multiple categories — already
                    # going to be processed under the alphabetically-first one.
                    deduped += 1
                    continue
                seen_series_uuids.add(series_rel.series.uuid)
            if language_filter_codes:
                detected_lang = self._extract_language_prefix(series_rel.series.name or "")
                if not self._matches_language_filter(detected_lang, language_filter_codes):
                    lang_filtered += 1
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

        skipped_pre = scanned - len(to_process) - deduped - lang_filtered - external_skipped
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
                "filter, a removed provider), run `[⚠ DANGER] Clean up` and Generate.",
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
        token = token.upper()
        if token in self._NON_LANGUAGE_TOKENS:
            return None
        return self._LANGUAGE_CODE_MAP.get(token)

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
        # Strip quality tokens and collapse repeated whitespace.
        title = self._QUALITY_TOKEN_RE.sub('', title)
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
        movies = self._generate_movies(settings, logger, refresh_urls=True, rewrite_nfo=rewrite_nfo)

        logger.info("")
        logger.info("=" * 60)
        logger.info("Rescan: series  (refresh_existing=True)")
        logger.info("=" * 60)
        series_settings = {**settings, "refresh_existing": True, "_rewrite_nfo": rewrite_nfo}
        series = self._generate_series(series_settings, logger)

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
        cron_expr = settings.get("schedule_cron") or "0 3 * * *"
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
        logger.info("Note: re-run 'Apply Schedule' after changing settings to refresh the snapshot.")

        warning = ""
        refresh_on = bool(snapshot.get("refresh_existing", False))
        if target == "generate_series" and not refresh_on:
            warning = (
                " ⚠️ 'Refresh Existing Series' is OFF — cron will only ADD new series, "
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
            msg = "No schedule registered. Click 'Apply Schedule' to enable auto-rescan."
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
                "  ⚠ Settings changed since last Apply Schedule: %s", ", ".join(drifted)
            )
            logger.warning(
                "    Cron is still running the OLD snapshot — click "
                "'[SCHEDULE] Apply / Update' to refresh it."
            )

        message = (
            f"Schedule {state} — cron '{cron_str}' ({tz_str}), "
            f"last run {last_run}, total runs {task.total_run_count}"
        )
        if drifted:
            message = (
                f"⚠ Settings changed since last Apply ({', '.join(drifted)}) — "
                f"re-click Apply Schedule to refresh the cron snapshot. " + message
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
            "message": f"Test fire enqueued ({action}); task id {async_result.id}. [SCHEDULE] Show status updates when the worker finishes (timestamp = completion time).",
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


try:
    from celery import shared_task as _vod2mlib_shared_task

    @_vod2mlib_shared_task(name=Plugin.SCHEDULED_TASK_CELERY_NAME)
    def _vod2mlib_scheduled_rescan(action="rescan_all", settings=None):
        """Celery entry point invoked by the periodic task registered via _apply_schedule.

        On completion, bumps PeriodicTask.last_run_at so Show Status reflects
        manual Test fire runs (which bypass beat) and updates beat-dispatched
        runs at *completion* time rather than dispatch-start. Without this the
        UI would show stale timestamps for Test fire clicks and silently mask
        ticks that beat dispatched but the worker rejected/failed.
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
except Exception as _celery_register_err:
    # Celery may not be importable in some environments. Log to stderr so the
    # cause is visible if the user wonders why scheduled rescans never run.
    import sys as _sys
    print(f"[vod2mlib] Celery task registration failed: {_celery_register_err}", file=_sys.stderr)
