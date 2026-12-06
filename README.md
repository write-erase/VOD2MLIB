<p align="center">
  <img src="logo.png" alt="VOD to Media Library" width="160">
</p>

<h1 align="center">VOD to Media Library</h1>

<p align="center">
  A Dispatcharr plugin that turns your VOD catalogue into <code>.strm</code> files and NFO metadata<br>
  that Jellyfin, Emby, Kodi and Channels DVR can index and play.
</p>

<p align="center">
  <a href="https://github.com/write-erase/VOD2MLIB/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/write-erase/VOD2MLIB?label=release"></a>
  <a href="https://github.com/write-erase/VOD2MLIB/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/write-erase/VOD2MLIB/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Dispatcharr v0.24.0 or later" src="https://img.shields.io/badge/Dispatcharr-v0.24.0%2B-blue">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#settings">Settings</a> ·
  <a href="#troubleshooting">Troubleshooting</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

---

## What it does

Dispatcharr knows about thousands of movies and series from your IPTV provider, but your media server can't see them. This plugin writes one small `.strm` file per movie and episode, each holding a link back to Dispatcharr, laid out the way media servers expect:

```
/VODS/Movies/Heat (1995)/Heat (1995).strm
/VODS/Movies/Heat (1995)/Heat (1995).nfo
/VODS/Series/Loki (2021)/tvshow.nfo
/VODS/Series/Loki (2021)/Season 01/Loki - S01E01 - Glorious Purpose.strm
```

Point your media server at that folder and the VOD shows up as a normal library. A nightly schedule keeps it up to date.

| Media server | Plays `.strm` files? |
|---|---|
| Jellyfin, Emby, Kodi | Yes |
| Channels DVR (Personal Media) | Yes |
| Plex | **No.** Plex indexes them but can't play them. See [Plex](#plex). |

> [!NOTE]
> **This is write-erase's fork** of [R3XCHRIS/VOD2MLIB](https://github.com/R3XCHRIS/VOD2MLIB), built on its v1.18.1. It adds [cleaner names](#cleaner-names), [library sync](#keeping-the-library-in-sync) and [language detection](#language-detection), all off by default. The official Dispatcharr catalogue installs upstream's version, not this one. What changed is in the [changelog](CHANGELOG.md).

## Contents

- [Quick start](#quick-start)
- [Install](#install)
- [Using it](#using-it)
- [Settings](#settings)
- [Features](#features): [cleaner names](#cleaner-names) · [keeping the library in sync](#keeping-the-library-in-sync) · [language detection](#language-detection)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Credits](#credits)

## Quick start

1. Map a host folder to `/VODS` in your Dispatcharr container, and share it with your media server ([how](#1-give-dispatcharr-a-folder)).
2. Download [`vod2mlib.zip`](https://github.com/write-erase/VOD2MLIB/releases/latest/download/vod2mlib.zip), then in Dispatcharr go to **Plugins → Import**, upload it and enable it.
3. In the plugin's settings, set **Dispatcharr URL** to an address your media server can reach, such as `http://192.168.1.10:9191`, and click **Save**.
4. Run **[LIBRARY] Catalogue snapshot** to check the plugin can see your VOD.
5. Run **[GENERATE] Movies** with Batch Size 10, and check the result in your media server.
6. Set up the [nightly rescan](#scheduled-rescans) to generate everything and keep it current.

## Install

### 1. Give Dispatcharr a folder

The plugin runs inside the Dispatcharr container and writes to `/VODS`. Map that to a folder on the host:

```yaml
# docker-compose.yml
services:
  dispatcharr:
    volumes:
      - /opt/dispatcharr-vods:/VODS
```

### 2. Install the plugin

Download [`vod2mlib.zip`](https://github.com/write-erase/VOD2MLIB/releases/latest/download/vod2mlib.zip) from the [latest release](https://github.com/write-erase/VOD2MLIB/releases/latest). In Dispatcharr, go to **Plugins → Import**, upload the zip, then enable the plugin.

> [!WARNING]
> Dispatcharr's **Check for Updates** compares against the official catalogue, which has upstream's v1.18.1. Accepting that "update" replaces this fork with upstream's version. To update this fork, import the new `vod2mlib.zip` instead.

The scheduled rescan needs `django-celery-beat`, which Dispatcharr already includes.

### 3. Share the folder with your media server

The `.strm` files are written inside the Dispatcharr container, so your media server needs to see the same folder. Pick the setup that matches yours:

<details>
<summary><b>Same host, both in Docker</b> (recommended)</summary>

Mount the same host folder into both containers. Read-only for the media server is good practice.

```yaml
services:
  dispatcharr:
    volumes:
      - /opt/dispatcharr-vods:/VODS              # the plugin writes here

  jellyfin:
    volumes:
      - /opt/dispatcharr-vods:/data/vods:ro      # the media server reads here
    # Jellyfin libraries: Movies → /data/vods/Movies, Shows → /data/vods/Series
```

</details>

<details>
<summary><b>Same host, media server not in Docker</b></summary>

Point the media server at the host folders directly: `/opt/dispatcharr-vods/Movies` and `/opt/dispatcharr-vods/Series`.

Dispatcharr writes as its own user (often UID `1000`). If your media server runs as a different user and can't read the files, give them the same UID, or run `chmod -R a+r /opt/dispatcharr-vods`.

</details>

<details>
<summary><b>Media server on another machine</b></summary>

Share the folder over NFS or SMB. For example, with NFS:

```bash
# On the Dispatcharr host:
echo "/opt/dispatcharr-vods 192.168.1.0/24(ro,sync,no_subtree_check)" >> /etc/exports
sudo exportfs -ra

# On the media server host:
sudo mount -t nfs dispatcharr-host:/opt/dispatcharr-vods /mnt/vods
# Then point the media server at /mnt/vods/Movies and /mnt/vods/Series.
```

</details>

> [!IMPORTANT]
> **Dispatcharr URL** is written into every `.strm` file. It's the address your media server's player opens when you press Play, so it must be reachable from the media server: a LAN IP on the same network, or a routable hostname (Tailscale, VPN, reverse proxy) from elsewhere. `localhost` and `127.0.0.1` don't work, and the plugin warns you if you use them.

## Using it

### First run

1. **[LIBRARY] Catalogue snapshot** shows how many movies and series Dispatcharr has, and lists your category names for the filters.
2. **[GENERATE] Movies** with Batch Size 10 writes the first ten. Check they appear and play.
3. Raise the batch size and run it again. Files already on disk are skipped, so each run only adds new ones.
4. **[GENERATE] Series** works the same way. Series are slower because each one's episode list is checked.

For a large catalogue, use the schedule instead of the buttons. A button run is cut off by your reverse proxy after about a minute (the run carries on, but you don't see the result); scheduled runs have no time limit.

### Scheduled rescans

1. Turn on **Refresh Existing Series**, so existing series pick up new episodes.
2. Set **Scheduled Action** to **Full rescan**, and the cron and timezone to taste (default: daily at 03:00 UTC).
3. Click **[SCHEDULE] Apply / Update**.
4. Click **[SCHEDULE] Test fire now** to check it works, and **[SCHEDULE] Show status** to see the last run.

The schedule saves a copy of your settings when you click Apply. **Click Apply again after changing any setting**; Show status warns you when they differ.

If you use [Remove titles the provider dropped](#keeping-the-library-in-sync), set both batch sizes to **All**, or the removal is skipped.

<details>
<summary>Set up your schedule on v1.14.1 or earlier?</summary>

Scheduled runs go through Dispatcharr's `dvr` Celery worker, to work around a plugin task registration issue in the default worker pool ([Dispatcharr#1244](https://github.com/Dispatcharr/Dispatcharr/issues/1244)). New setups need nothing. If your schedule was created on v1.14.1 or earlier, click **[SCHEDULE] Apply / Update** once so it uses the new route.

</details>

### Actions

| Action | What it does |
|---|---|
| **[LIBRARY] Catalogue snapshot** | Counts movies and series and lists category names. Read-only. |
| **[GENERATE] Movies** / **Series** | Writes files for the next batch. Files already on disk are skipped. |
| **[GENERATE] Full rescan** | Movies and series, refreshing every existing `.strm`. This is what the schedule runs. |
| **[LIBRARY] Rewrite NFO files** | A full rescan that also rewrites NFO files that differ from current settings. Asks first, because hand edits are lost. |
| **[LIBRARY] Scan external libraries** | Rebuilds the [external library](#keeping-the-library-in-sync) index. Read-only. |
| **[SCHEDULE] Show status** / **Test fire now** / **Apply / Update** / **Unschedule** | Manage the nightly rescan. |
| **[⚠ DANGER] Clean up Movies** / **Series** | Deletes every `.strm` and `.nfo` the plugin wrote. Your own files (artwork, subtitles) are kept. |

## Settings

Grouped as in the plugin's Settings tab. Everything marked *off by default* changes nothing until you turn it on.

> [!TIP]
> Settings that change folder names (marked 🔁) never rename existing folders; they write new ones beside the old. Turn on **Remove titles the provider dropped** to clear the old ones on the next full run, or run **Clean up** and generate again.

<details open>
<summary><b>Paths & hosts</b></summary>

| Setting | What it does |
|---|---|
| Root Folder for Movies / Series | Where files are written inside the container. Defaults `/VODS/Movies` and `/VODS/Series`. |
| Dispatcharr URL | The address written into every `.strm`. Must be reachable from your media server. |

</details>

<details>
<summary><b>Movies</b></summary>

| Setting | What it does |
|---|---|
| Batch Size | How many new movies to write per run. |
| Generate Movie NFO Files | Write metadata files (title, year, genres, plot, rating, IDs, poster). |
| Omit `<title>` from NFO files | Leave the title out so Jellyfin and Emby take it from TMDB. Off by default. |
| Write detected language to NFO | Movies and series. Writes a `<language>` tag; see [language detection](#language-detection). Off by default. |
| Suffix filenames with detected language | Movies and series. Adds `- [Spanish]` and so on, so two languages of the same title don't collide. Off by default. 🔁 |
| Nest Movies by Category | Put movies in subfolders named after their M3U category. Off by default. 🔁 |
| Dedupe Movies Across Categories | With nesting on, a movie in several categories goes in the first one only. Off by default. |
| Append TMDB ID to folder names | Adds a TMDB tag such as `{tmdb-378}` to movie and series folders, so media servers match exactly. Off by default. 🔁 |
| TMDB Folder Tag Format | `{tmdb-123}` for Plex and Channels DVR (default), or `[tmdbid-123]` for Jellyfin and Emby. 🔁 |
| Don't pin .strm files to a specific provider stream | Lets Dispatcharr fail over between providers. Needs a Dispatcharr build with VOD failover ([#1398](https://github.com/Dispatcharr/Dispatcharr/pull/1398)). Off by default. |
| Category Filter (include only) | Movies and series. Only generate categories starting with these comma-separated prefixes, e.g. `[EN],[FR]`. Matches the category, not the title. |
| Category Exclude (block list) | Movies and series. Skip categories starting with these, e.g. `FOR ADULTS,XXX`. Content with no category is never excluded. |

</details>

<details>
<summary><b>Naming</b></summary>

| Setting | What it does |
|---|---|
| Strip provider tags from titles | Removes tags like `-TOP - `, `4K-TOP - `, `-D+ - ` and `SHWT - `. Off by default. 🔁 |
| Extra title prefixes to strip | Your own tags, comma-separated. `re:` entries are regular expressions. 🔁 |
| Name folders from TMDB | Use TMDB's title and year when a TMDB ID is known. Off by default. 🔁 |
| TMDB API key / TMDB title language | Your free TMDB key, and the language titles come back in (default `en-US`). |
| Add tag to NFO titles / Tag position | Adds text such as `[VOD]` before or after titles in the NFO files. Folder names don't change. |

More in [Cleaner names](#cleaner-names).

</details>

<details>
<summary><b>Language</b></summary>

| Setting | What it does |
|---|---|
| Language Sync Filter (include only) | Only generate titles in these languages, e.g. `es,en`. Empty means all. |
| Nest Movies by Detected Language | Put movies in language subfolders such as `Movies/Spanish/`. Off by default. 🔁 |

More in [Language detection](#language-detection).

</details>

<details>
<summary><b>Series</b></summary>

| Setting | What it does |
|---|---|
| Batch Size (Series) | How many series to process per run. |
| Generate Series NFO Files | Write `tvshow.nfo` and an NFO per episode. |
| Refresh Existing Series | Re-check existing series for new episodes and refresh their links. Turn on for scheduled rescans. |
| Nest Series by Category | Put series in subfolders named after their M3U category. Off by default. 🔁 |
| Dedupe Series Across Categories | With nesting on, a series in several categories goes in the first one only. Off by default. |
| Nest Series by Detected Language | Put series in language subfolders such as `Series/Spanish/`. Off by default. 🔁 |

</details>

<details>
<summary><b>Library maintenance</b></summary>

| Setting | What it does |
|---|---|
| Remove titles the provider dropped | Delete files for titles and episodes no longer in the catalogue. Off by default. |
| External movie / series libraries | Skip titles you already have in other libraries. |

More in [Keeping the library in sync](#keeping-the-library-in-sync).

</details>

<details>
<summary><b>Auto-rescan schedule</b></summary>

| Setting | What it does |
|---|---|
| Auto-Rescan Schedule (cron) | Five-field cron. Default `0 3 * * *`, daily at 03:00. |
| Schedule Timezone | e.g. `America/Chicago`. Empty means UTC. Daylight saving is handled. |
| Scheduled Action | What runs: Full rescan is recommended. |

</details>

## Features

### Cleaner names

Plex and Channels DVR match artwork on the folder name, so provider junk in titles means placeholder posters. Three settings help, all off by default:

- **Strip provider tags from titles** removes leading tags such as `-TOP - `, `-D+ - `, `-AMZ - `, `4K-TOP - ` and known source tags (`SHWT`, `AMZ`, `NF`, `DSNP`, `HMAX`, `ATVP`, `PCOK`, `HULU`, `TOP` and a few more) when followed by ` - ` or `|`. Real titles like `TOP GUN`, `X-Men` and `AC-130` are left alone.
- **Extra title prefixes to strip** handles your provider's own tags. `VIP` removes `VIP - Title` and `VIP| Title`, but not `VIPER` or `Vip Title`. An entry starting with `re:` is a regular expression removed anywhere, episode names included: `re:\s*\[MULTI\]$`.
- **Name folders from TMDB** names the folder, files and NFO title from TMDB whenever a title has a TMDB ID, so `SHWT - Langer (2025)` becomes `Langer (2025)`. Get a free API key at [themoviedb.org](https://www.themoviedb.org/settings/api). Each ID is looked up once and cached.

Leading bracket tags like `[4K] ` and `(ES) ` are stripped from folder names too. Numbers in brackets are kept, so `(500) Days of Summer` stays intact.

**Tagging streamed titles.** **Add tag to NFO titles** puts text such as `[VOD]` in movie and series titles, so your player shows which titles are streamed. It also writes an NFO `<tag>` you can filter on.

**Updating existing NFO files.** Generate never overwrites an NFO file, so your own edits are safe, but title changes don't reach files that already exist. **[LIBRARY] Rewrite NFO files** rewrites every NFO that differs from what the current settings would write. It asks first, because hand edits to those files are lost.

### Keeping the library in sync

**Remove titles the provider dropped.** After a run that went through the whole catalogue, this deletes the files of movies, series and episodes that are no longer in it: removed by your provider, excluded by a filter, found in an external library, or left behind under an old folder name. Folders holding your own files are kept.

It's careful by design:

- It only runs when no batch limit cut the run short, so set both batch sizes to **All**.
- It never touches the episodes of a series whose episode list came back empty.
- It refuses to delete more than half of a library in one run, since a provider outage looks just like everything being removed. The log says when that happens; **Clean up** is the tool if you really did drop most of it.

**External libraries.** If you already own some of these titles, list your existing libraries in **External movie libraries** and **External series libraries** (paths inside the Dispatcharr container; mount them read-only). The plugin reads TMDB and IMDb IDs from their NFO files (`<uniqueid>`, `<tmdbid>`, `<imdbid>`, `<imdb_id>`) and from folder or file name tags (`{tmdb-123}`, `[tmdbid-123]`, `{imdb-tt123}`). Those titles are skipped, and anything generated for them earlier is removed from the VOD folder. A series is matched as a whole show.

Nothing in the external folders is ever changed, and a path that overlaps the plugin's own output is refused. The index is rebuilt by **[LIBRARY] Scan external libraries** and at the start of every full rescan.

> [!NOTE]
> The TMDB name cache and the external library index are kept in a hidden `.vod2mlib` folder inside your Movies or Series folder. Media servers ignore it, and Clean up leaves it alone.

### Language detection

Many providers put the language at the start of a title: `EN - Title`, `(ES) Title`, `▪NL▪ Title`. The plugin can read that prefix and use it to:

- write a `<language>` tag into the NFO, so Jellyfin fetches TMDB text in that language. It doesn't set the audio language; that only comes from the stream itself.
- add `- [Spanish]` to file names (or `[Spanish]` to series folders), so two languages of the same title don't overwrite each other.
- generate only the languages you list in **Language Sync Filter**. Titles with no detected language are skipped once a filter is set.
- sort movies and series into language subfolders such as `Movies/Spanish/`, with `Unknown Language/` for the rest.

Detection reads the title only, never the category. If your provider marks language in the category, use **Category Filter** or **Category Exclude** instead.

<details>
<summary>Which codes are recognised</summary>

All ISO 639-1 two-letter codes, common three-letter codes (`GER`/`DEU`, `FRE`/`FRA` and so on) and some provider shorthand. When a code is unclear the plugin writes no language rather than a wrong one. A few codes are treated specially, based on real catalogues:

| Prefix | Read as | Why |
|---|---|---|
| `SE` | Swedish | ISO `se` is Northern Sami, but providers use it for Sweden. |
| `IR`, `GR`, `IL`, `AL`, `PH`, `QC`, `DK` | Persian, Greek, Hebrew, Albanian, Filipino, French, Danish | Country codes used as language tags. |
| `NF` | not a language | Netflix, a source label. |
| `AS` | not a language | An "Asia" bucket mixing several languages. |
| `IN`, `PK` | not a language | Each covers several languages. |
| `SC` | not a language | Used inconsistently. |

To change these, edit `_LANGUAGE_CODE_MAP` and `_NON_LANGUAGE_TOKENS` in `plugin.py`. Run **[LIBRARY] Catalogue snapshot** first to see your provider's category names.

</details>

## Plex

Plex can't play `.strm` files: it indexes them, but the link inside won't play, and it has been an open feature request for years. Alternatives:

- **Jellyfin alongside Plex.** Run Jellyfin next to Plex and point it at the same folder.
- **Channels DVR** (Personal Media), **Emby** or **Kodi** all work.

## Troubleshooting

### Setup and scheduling

<details>
<summary>"Unknown action" error</summary>

Dispatcharr is still running an older copy of the plugin. Restart it (`docker restart dispatcharr`), or disable and re-enable the plugin.

</details>

<details>
<summary>The schedule is registered but never runs</summary>

**[SCHEDULE] Show status** should show a last run after the first scheduled time. If it still says `never`:

- Check that Celery beat is running in your Dispatcharr setup.
- Look in the container logs for `core.scheduling Updated periodic task 'vod2mlib.auto_rescan'`.
- Click **[SCHEDULE] Test fire now**. If that works, the problem is the scheduler, not the plugin.

</details>

<details>
<summary>The schedule runs but no new episodes appear</summary>

**Refresh Existing Series** is probably off, so the schedule only adds new series. Turn it on and click **[SCHEDULE] Apply / Update** again.

</details>

<details>
<summary>Some series fail to generate</summary>

The run summary lists each failed series and its error, usually a provider timeout or bad episode data. The rest of the batch carries on.

</details>

<details>
<summary>My provider complains about too many requests (HTTP 429)</summary>

Fixed in v1.18.1, which this fork includes. A rescan now only asks the provider for series it has changed, one request at a time. The log shows how many requests each run made (`Provider episode fetches this run`).

</details>

<details>
<summary>Button runs time out with a 504</summary>

Your reverse proxy stops waiting after about a minute, but the run keeps going. Use smaller batches for button runs, and the schedule for full runs; scheduled runs have no time limit.

</details>

### Playback

<details>
<summary>The media server can't see the files</summary>

The folder isn't shared with the media server. See [Share the folder with your media server](#3-share-the-folder-with-your-media-server).

</details>

<details>
<summary>The files show up but won't play</summary>

Open a `.strm` file in a text editor: it holds one link. Try it from the media server's machine with `curl -I <link>`. If that fails, **Dispatcharr URL** isn't reachable from there. Fix it, then run **[GENERATE] Full rescan**, which rewrites every `.strm` and keeps your NFO edits.

</details>

<details>
<summary>Titles played before but fail after a few days</summary>

Emby or Jellyfin says "No compatible streams", or Channels DVR shows 404s, on titles that used to play. This is a Dispatcharr bug: it gives VOD items new IDs on every M3U refresh, so links your media server saved go stale ([Dispatcharr#961](https://github.com/Dispatcharr/Dispatcharr/issues/961)). The plugin can't work around it, because media servers only re-read `.strm` files when they rescan the library.

The fix ([Dispatcharr#1315](https://github.com/Dispatcharr/Dispatcharr/pull/1315)) is on Dispatcharr's `dev` image. Switching to it makes old links work again, using the stream ID in each link (so leave **Don't pin .strm files to a specific provider stream** off):

```yaml
services:
  dispatcharr:
    image: ghcr.io/dispatcharr/dispatcharr:dev    # instead of :latest
```

</details>

<details>
<summary>"All profiles at capacity" on TiviMate or other Android players</summary>

A Dispatcharr bug, not a `.strm` problem ([Dispatcharr#451](https://github.com/Dispatcharr/Dispatcharr/issues/451)). These players open several connections to probe a file, and Dispatcharr counts each one against your provider's limit. The community plugin [dispatcharr_vod_fix](https://github.com/cedric-marcoux/dispatcharr_vod_fix) fixes it.

</details>

### Library

<details>
<summary>Jellyfin or Emby downloads tens of gigabytes of images</summary>

Media servers fetch artwork for every item, and a large VOD library can pull 70 GB or more. Turning off the library's image fetchers isn't enough: Jellyfin still fetches cast and crew photos ([feature request](https://features.jellyfin.org/posts/1646/disable-actors-metadata)). Turn off the library's **metadata downloaders** too, so it never builds a cast list.

You don't lose anything: this plugin's NFO files already carry the title, year, genres, plot, rating, TMDB ID and poster, so the library still looks complete.

In Jellyfin: **Dashboard → Libraries → your VOD library → Manage Library**, untick the metadata downloaders and image fetchers, ideally before the first scan. If it already happened, delete the cached images and rescan with them off. A scheduled metadata refresh would fetch them again, and so does clicking a blank cast photo ([jellyfin#8288](https://github.com/jellyfin/jellyfin/issues/8288)).

</details>

<details>
<summary>Folders like <code>Aladdin (2026) (2026)</code></summary>

A bug fixed in v1.5. Old folders aren't renamed: run **[⚠ DANGER] Clean up Movies**, then generate again. Your own files in those folders are kept.

</details>

<details>
<summary>Hand-picking titles into Emby instead of importing everything</summary>

[VodLink](https://github.com/jdfrey1/vodlink) reads this plugin's output and lets you browse your VOD and link individual titles into an Emby library. Keep **Generate NFO Files** on if you use it. To filter at generation time instead, use **Category Filter** and **Category Exclude**.

</details>

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install pytest pyflakes
python3 -m pytest tests/ -v
python3 -m pyflakes plugin.py tests/
```

The tests need no Django or Dispatcharr. `tests/test_helpers.py` covers the helpers; `tests/test_upstream_issues.py` also runs Generate end to end against stand-in Dispatcharr models and a temporary folder.

**CI** (`.github/workflows/ci.yml`) runs on every pull request, on Python 3.9 and 3.13: pyflakes, a check that `plugin.json` and `plugin.py` agree, and the tests.

**Releases.** Bump the version in `plugin.py` and `plugin.json`, merge, and publish a GitHub release tagged `v<version>` on `main`. `.github/workflows/release.yml` checks the tag matches the version, runs the tests, and attaches `vod2mlib.zip` and its SHA-256. To add the zip to an existing release, run the workflow from the Actions tab.

<details>
<summary>How the plugin is put together</summary>

- Everything lives in `plugin.py`: a `Plugin` class with `fields`, `actions` and `run()`, per Dispatcharr's plugin contract.
- `plugin.json` repeats the settings and actions for the [Dispatcharr Plugins catalogue](https://github.com/Dispatcharr/Plugins) and the pre-enable preview. Keep both files in the same order; CI fails when they differ.
- The schedule is a `django-celery-beat` `PeriodicTask` running the `vod2mlib.scheduled_rescan` task, which creates a fresh `Plugin()` with the settings saved at Apply time.
- The logo is generated: replace `tools/source_logo.png` and run `python3 tools/build_logo.py`.

</details>

## Credits

- **[shedunraid](https://github.com/shedunraid)** wrote the original plugin, v0.x to v1.3 ([repo](https://github.com/shedunraid/VOD2MLIB)).
- **[R3XCHRIS](https://github.com/R3XCHRIS)** maintained it from v1.4, adding scheduling and many fixes, and listed it in the [official Dispatcharr catalogue](https://github.com/Dispatcharr/Plugins/tree/main/plugins/vod2mlib).
- **[northernpowerhouse](https://github.com/northernpowerhouse)** contributed language detection.
- **[write-erase](https://github.com/write-erase/VOD2MLIB)** maintains this fork, starting at v1.0.0.

MIT License. Full history in the [changelog](CHANGELOG.md).
