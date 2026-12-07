<h1 align="center">
  <img src=".github/readme-logo.png" alt="" width="160"><br>
  VOD to Media Library
</h1>

<p align="center">
  A Dispatcharr plugin that turns your VOD catalogue into <code>.strm</code> files and NFO metadata<br>
  that Jellyfin, Emby, Kodi and Channels DVR can index and play.
</p>

<p align="center">
  <a href="https://github.com/write-erase/VOD2MLIB/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/write-erase/VOD2MLIB?label=release"></a>
  <a href="https://github.com/write-erase/VOD2MLIB/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/write-erase/VOD2MLIB/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Dispatcharr v0.34.0 or later" src="https://img.shields.io/badge/Dispatcharr-v0.34.0%2B-blue">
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
- [Features](#features): [filters](#filters) · [cleaner names](#cleaner-names) · [keeping the library in sync](#keeping-the-library-in-sync) · [language detection](#language-detection) · [after each run](#after-each-run)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Credits](#credits)

## Quick start

1. Map a host folder to `/VODS` in your Dispatcharr container, and share it with your media server ([how](#1-give-dispatcharr-a-folder)).
2. Download [`vod2mlib.zip`](https://github.com/write-erase/VOD2MLIB/releases/latest/download/vod2mlib.zip), then in Dispatcharr go to **Plugins → Import**, upload it, approve its permissions and enable it.
3. In the plugin's settings, set **Dispatcharr URL** to an address your media server can reach, such as `http://192.168.1.10:9191`, and click **Save**.
4. Run **Catalogue snapshot** to check the plugin can see your VOD.
5. Run **Generate movies** with **Movies per run** set to 10, and check the result in your media server.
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

Download [`vod2mlib.zip`](https://github.com/write-erase/VOD2MLIB/releases/latest/download/vod2mlib.zip) from the [latest release](https://github.com/write-erase/VOD2MLIB/releases/latest). In Dispatcharr, go to **Plugins → Import**, upload the zip, then enable the plugin and approve the permissions it asks for (below).

> [!NOTE]
> This fork is numbered from 2.0.0, above upstream's 1.x in the official catalogue, so Dispatcharr's **Check for Updates** won't offer upstream's version over it. To update this fork, import the new `vod2mlib.zip`.

Needs Dispatcharr v0.34.0 or later. When you enable it, Dispatcharr asks you to approve three permissions: writing files outside the plugin's own folder (your Movies and Series folders), reaching the internet (your provider through Dispatcharr, and TMDB if you turn on TMDB names), and running in the background.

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

1. **Catalogue snapshot** shows how many movies and series each provider has, and lists your category names for the filters.
2. **Generate movies** with **Movies per run** set to 10 writes the first ten. Check they appear and play.
3. Raise the batch size and run it again. Files already on disk are skipped, so each run only adds new ones.
4. **Generate series** works the same way. Series are slower because each one's episode list is checked.

Generate, Full rescan and Rewrite NFO files run in the background with a progress bar, so even a full catalogue can be generated from the buttons. The result shows when the run finishes, and stays in the plugin's task history.

### Scheduled rescans

1. Turn on **Check existing series for new episodes**, so existing series pick up new episodes.
2. Under **Nightly rescan**, pick **When** (default: every day at 3:00), your **Timezone**, and set **What to run** to **Full rescan**.
3. Click **Save schedule**.
4. Click **Run the scheduled job now** to check it works, and **Schedule status** to see the last run.

The schedule saves a copy of your settings when you click Apply. **Click Apply again after changing any setting**; Show status warns you when they differ.

If you use [Remove titles the provider dropped](#keeping-the-library-in-sync), set **Movies per run** and **Series per run** to **All**, or the removal is skipped.

<details>
<summary>Set up your schedule on v1.14.1 or earlier?</summary>

Scheduled runs go through Dispatcharr's `dvr` Celery worker, to work around a plugin task registration issue in the default worker pool ([Dispatcharr#1244](https://github.com/Dispatcharr/Dispatcharr/issues/1244)). New setups need nothing. If your schedule was created on v1.14.1 or earlier, click **Save schedule** once so it uses the new route.

</details>

### Actions

| Action | What it does |
|---|---|
| **Catalogue snapshot** | Counts movies and series per provider and lists category names. Also refreshes the provider list in Filters. Read-only. |
| **Generate movies** / **Generate series** | Writes files for the next batch. Files already on disk are skipped. |
| **Full rescan** | Movies and series, refreshing every existing `.strm`. This is what the schedule runs. |
| **Rewrite NFO files** | A full rescan that also rewrites NFO files that differ from current settings. Asks first, because hand edits are lost. |
| **Test media server** / **Send test Discord message** | Check the settings under [After each run](#after-each-run) without running anything. |
| **Scan your libraries** | Rebuilds the [external library](#keeping-the-library-in-sync) index. Read-only. |
| **Save schedule** / **Schedule status** / **Run the scheduled job now** / **Turn off schedule** | Manage the nightly rescan. |
| **Delete generated movies** / **Delete generated series** | Deletes every `.strm` and `.nfo` the plugin wrote. Your own files (artwork, subtitles) are kept. |

## Settings

Settings are grouped into sections that open and close. Setup, Movies, Series and Nightly rescan start open; the rest start closed, and everything in them is off or empty until you change it.

> [!TIP]
> Settings marked 🔁 change folder or file names. Existing folders are never renamed; new ones are written beside them. Turn on **Remove titles the provider dropped** to clear the old ones on the next full run, or use **Delete generated movies** / **series** and generate again.

<details open>
<summary><b>Setup</b></summary>

| Setting | What it does |
|---|---|
| Dispatcharr URL | Written into every .strm file. Use an address your media server can reach, not localhost. |
| Movies folder | Where movie folders are written, as a path inside the Dispatcharr container. |
| Series folder | Where series folders are written, as a path inside the Dispatcharr container. |

</details>

<details open>
<summary><b>Movies</b></summary>

| Setting | What it does |
|---|---|
| Movies per run | How many new movies Generate movies writes each time. Already-written movies are skipped. |
| Write movie NFO files | Title, year, genres, plot, rating, IDs and poster, for your media server to read. |
| Group movies by category | Put each movie in a subfolder named after its provider category. 🔁 |
| One copy per movie | When grouping by category, put a movie that's in several categories in the first one only. |
| Group movies by language | Put each movie in a subfolder for the language in its title, such as Spanish. 🔁 |
| Skip movies older than | A year, such as 2000. 0 keeps every year. Movies with no year are kept. |

</details>

<details open>
<summary><b>Series</b></summary>

| Setting | What it does |
|---|---|
| Series per run | How many series Generate series processes each time. Series are slower than movies. |
| Write series NFO files | A tvshow.nfo per series and an NFO per episode. |
| Check existing series for new episodes | Turn on for the nightly rescan, so series you already have get new episodes. |
| Group series by category | Put each series in a subfolder named after its provider category. 🔁 |
| One copy per series | When grouping by category, put a series that's in several categories in the first one only. |
| Group series by language | Put each series in a subfolder for the language in its title, such as Spanish. 🔁 |
| Skip series older than | A year, such as 2015, by the year the series started. 0 keeps every year. Series with no year are kept. |

</details>

<details open>
<summary><b>Nightly rescan</b></summary>

| Setting | What it does |
|---|---|
| When | Every day at 3:00 (default) or 5:00, every 12 or 6 hours, every Sunday, or Custom. Click Save schedule after changing. |
| Custom schedule (cron) | Used when When is Custom: minute, hour, day of month, month, day of week. |
| Timezone | The timezone the schedule runs in. |
| What to run | Full rescan (recommended), movies only, series only, or just a catalogue snapshot. |

</details>

<details>
<summary><b>Filters</b></summary>

| Setting | What it does |
|---|---|
| Only these providers | Leave empty for all. A new provider shows here after you run Catalogue snapshot. |
| Only these categories | Leave empty for all. The list comes from Catalogue snapshot. |
| Skip these categories | Titles with no category are never skipped. |
| Only these languages | Only titles in these languages, read from the start of the title (ES - Title) or else from the category. Leave empty for all. |
| Titles with no language | When Only these languages is set: what to do with titles whose language isn't in the title or category. |

More in [Filters](#filters).

</details>

<details>
<summary><b>Folder and file names</b></summary>

| Setting | What it does |
|---|---|
| Remove provider tags | Removes tags like -TOP -, 4K-TOP -, -D+ - and SHWT - from names. Renames affected folders. 🔁 |
| Also remove | Your own tags, one per line or comma-separated. Start a line with re: for a regular expression. 🔁 |
| Use TMDB names | Name folders and files from TMDB's title and year when a title has a TMDB ID. Needs a TMDB key. 🔁 |
| TMDB API key | Free from themoviedb.org → Settings → API. The v3 key or the read access token both work. |
| TMDB name language | The language TMDB names come back in. Default English (US). |
| Add TMDB ID to folder names | Adds a tag such as {tmdb-378} so your media server matches the exact title. Renames folders. 🔁 |
| TMDB ID format | `{tmdb-123}` for Plex and Channels DVR (default), or `[tmdbid-123]` for Jellyfin and Emby. 🔁 |
| Add language to names | Adds - [Spanish] and so on, so two languages of the same title don't overwrite each other. 🔁 |

More in [Cleaner names](#cleaner-names).

</details>

<details>
<summary><b>NFO files</b></summary>

| Setting | What it does |
|---|---|
| Tag titles with | Text added to every movie and series title, such as [VOD], so streamed titles stand out. Use Rewrite NFO files to update existing ones. |
| Tag position | Before or after the title. |
| Leave out titles | Let Jellyfin and Emby take titles from TMDB instead of the NFO. |
| Write the title's language | Adds a <language> tag from the title prefix, so Jellyfin fetches TMDB text in that language. |

</details>

<details>
<summary><b>Library sync</b></summary>

| Setting | What it does |
|---|---|
| Remove titles the provider dropped | After a full run with batch sizes set to All, delete files for titles no longer in the catalogue. Won't delete more than half a library at once. |
| Movies you already have | Paths to your own movie libraries inside the container, one per line. Those titles are skipped. Nothing there is changed. |
| Series you already have | Paths to your own TV libraries inside the container, one per line. |

More in [Keeping the library in sync](#keeping-the-library-in-sync).

</details>

<details>
<summary><b>After each run</b></summary>

| Setting | What it does |
|---|---|
| Tell your media server | Asks it to rescan its libraries when a run added, removed or rewrote titles, so changes show up right away. |
| Media server address | As Dispatcharr reaches it. Usual ports: Jellyfin and Emby 8096, Channels DVR 8089, Kodi 8080. |
| Media server key | Jellyfin or Emby API key (Dashboard → API Keys), or user:password for Kodi. Channels DVR needs none. |
| Discord webhook URL | Posts a summary of each run to this Discord channel. Leave empty for none. |
| Discord posts | When something changed or went wrong (default), every run, or only when something went wrong. |

More in [After each run](#after-each-run).

</details>

<details>
<summary><b>Advanced</b></summary>

| Setting | What it does |
|---|---|
| Let Dispatcharr pick the stream | Leaves the stream ID out of links so Dispatcharr can fail over between providers. Needs a Dispatcharr build with VOD failover. |
| Only categories starting with | Comma-separated beginnings of category names, such as [EN], [FR]. Works with the dropdowns under Filters. |
| Skip categories starting with | Comma-separated beginnings of category names to leave out, such as FOR ADULTS, XXX. |

</details>

## Features

### Filters

Under **Filters** you choose what gets generated. Each one is empty by default, which means everything.

- **Only these providers** lists your M3U accounts that have movies or series, by name.
- **Only these categories** and **Skip these categories** list your provider's category names, with how many titles each has. Titles with no category are never skipped.
- **Only these languages** uses the language at the start of a title, such as `ES - Title`, or else in its category, such as `ES | Drama`. **Titles with no language** decides what happens to titles that have neither; see [language detection](#language-detection).

All of them work together. **Movies** and **Series** also have **Skip … older than**, by year: `2000` drops older movies but keeps titles with no year.

The provider and category lists come from Dispatcharr's database. If you add a provider or your provider adds categories, run **Catalogue snapshot** and the lists update. To match many categories at once by how their names start, such as everything beginning `[EN]`, use **Only categories starting with** under **Advanced**.

Changing a filter doesn't remove what was already generated, unless **Remove titles the provider dropped** is on.

### Cleaner names

Plex and Channels DVR match artwork on the folder name, so provider junk in titles means placeholder posters. Three settings help, all off by default:

- **Remove provider tags** removes leading tags such as `-TOP - `, `-D+ - `, `-AMZ - `, `4K-TOP - ` and known source tags (`SHWT`, `AMZ`, `NF`, `DSNP`, `HMAX`, `ATVP`, `PCOK`, `HULU`, `TOP` and a few more) when followed by ` - ` or `|`. Real titles like `TOP GUN`, `X-Men` and `AC-130` are left alone.
- **Also remove** handles your provider's own tags. `VIP` removes `VIP - Title` and `VIP| Title`, but not `VIPER` or `Vip Title`. An entry starting with `re:` is a regular expression removed anywhere, episode names included: `re:\s*\[MULTI\]$`.
- **Use TMDB names** names the folder, files and NFO title from TMDB whenever a title has a TMDB ID, so `SHWT - Langer (2025)` becomes `Langer (2025)`. Get a free API key at [themoviedb.org](https://www.themoviedb.org/settings/api). Each ID is looked up once and cached.

Leading bracket tags like `[4K] ` and `(ES) ` are stripped from folder names too. Numbers in brackets are kept, so `(500) Days of Summer` stays intact.

**Tagging streamed titles.** **Tag titles with** puts text such as `[VOD]` in movie and series titles, so your player shows which titles are streamed. It also writes an NFO `<tag>` you can filter on.

**Updating existing NFO files.** Generate never overwrites an NFO file, so your own edits are safe, but title changes don't reach files that already exist. **Rewrite NFO files** rewrites every NFO that differs from what the current settings would write. It asks first, because hand edits to those files are lost.

### Keeping the library in sync

**Remove titles the provider dropped.** After a run that went through the whole catalogue, this deletes the files of movies, series and episodes that are no longer in it: removed by your provider, excluded by a filter, found in an external library, or left behind under an old folder name. Folders holding your own files are kept.

It's careful by design:

- It only runs when no batch limit cut the run short, so set **Movies per run** and **Series per run** to **All**.
- It never touches the episodes of a series whose episode list came back empty.
- It refuses to delete more than half of a library in one run, since a provider outage looks just like everything being removed. The log says when that happens; **Delete generated movies** / **series** is the tool if you really did drop most of it.

**External libraries.** If you already own some of these titles, list your existing libraries in **Movies you already have** and **Series you already have** (under **Library sync**) (paths inside the Dispatcharr container; mount them read-only). The plugin reads TMDB and IMDb IDs from their NFO files (`<uniqueid>`, `<tmdbid>`, `<imdbid>`, `<imdb_id>`) and from folder or file name tags (`{tmdb-123}`, `[tmdbid-123]`, `{imdb-tt123}`). Those titles are skipped, and anything generated for them earlier is removed from the VOD folder. A series is matched as a whole show.

Nothing in the external folders is ever changed, and a path that overlaps the plugin's own output is refused. The index is rebuilt by **Scan your libraries** and at the start of every full rescan.

> [!NOTE]
> The TMDB name cache and the external library index are kept in a hidden `.vod2mlib` folder inside your Movies or Series folder. Media servers ignore it, and the Delete actions leave it alone.

### Language detection

Many providers put the language at the start of a title: `EN - Title`, `EN: Title`, `(ES) Title`, `▪NL▪ Title`. The plugin can read that prefix and use it to:

- write a `<language>` tag into the NFO, so Jellyfin fetches TMDB text in that language. It doesn't set the audio language; that only comes from the stream itself.
- add `- [Spanish]` to file names (or `[Spanish]` to series folders), so two languages of the same title don't overwrite each other.
- generate only the languages you list in **Only these languages**. For this, a title without a language prefix gets the language from its category instead: a leading or trailing tag (`EN | Action`, `ESP: Documentales`, `Movies | EN`) or a language name (`ENGLISH MOVIES`, `LATINO`). Titles with no language in either are skipped, unless **Titles with no language** is set to **Keep them**.
- sort movies and series into language subfolders such as `Movies/Spanish/`, with `Unknown Language/` for the rest.

Providers differ, so run **Catalogue snapshot** first: it counts how many titles have each language, and whether it was found in the title or the category. If most show as "No language found", filter by category instead, or set **Titles with no language** to **Keep them**. The NFO tag, file-name suffix and language folders use the title only.

<details>
<summary>Which codes are recognised</summary>

All ISO 639-1 two-letter codes, common three-letter codes (`GER`/`DEU`, `FRE`/`FRA` and so on) and some provider shorthand. When a code is unclear the plugin writes no language rather than a wrong one. A few codes are treated specially, based on real catalogues:

| Prefix | Read as | Why |
|---|---|---|
| `UK`, `GB`, `US`, `USA`, `AU`, `NZ` | English | Country tags. ISO `uk` is Ukrainian, but on IPTV lists `UK` means Britain; Ukrainian is `UA`. |
| `ESP` | Spanish | Common provider tag for Spain. |
| `SE` | Swedish | ISO `se` is Northern Sami, but providers use it for Sweden. |
| `IR`, `GR`, `IL`, `AL`, `PH`, `QC`, `DK` | Persian, Greek, Hebrew, Albanian, Filipino, French, Danish | Country codes used as language tags. |
| `NF` | not a language | Netflix, a source label. |
| `AS` | not a language | An "Asia" bucket mixing several languages. |
| `IN`, `PK` | not a language | Each covers several languages. |
| `SC` | not a language | Used inconsistently. |

To change these, edit `_LANGUAGE_CODE_MAP` and `_NON_LANGUAGE_TOKENS` in `plugin.py`. Run **Catalogue snapshot** first to see your provider's category names.

</details>

### After each run

Two optional extras under **After each run**:

- **Tell your media server** asks Jellyfin, Emby, Channels DVR or Kodi to rescan its libraries when a run added, removed or rewrote titles, so new movies and episodes show up straight away instead of at the server's next scheduled scan. Enter its address as Dispatcharr can reach it, plus a key: a Jellyfin or Emby API key (from the server's **Dashboard → API Keys**), or `user:password` for Kodi. Channels DVR needs none.
- **Discord webhook URL** posts a summary card for each run: movies and episodes added, titles removed, errors, and how long it took. By default it posts only when something changed or went wrong; **Discord posts** can switch that to every run or only problems.

Use **Test media server** and **Send test Discord message** to check them. A media server or Discord that's down never fails a run; the log says what went wrong.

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

**Schedule status** should show a last run after the first scheduled time. If it still says `never`:

- Check that Celery beat is running in your Dispatcharr setup.
- Look in the container logs for `core.scheduling Updated periodic task 'vod2mlib.auto_rescan'`.
- Click **Run the scheduled job now**. If that works, the problem is the scheduler, not the plugin.

</details>

<details>
<summary>The schedule runs but no new episodes appear</summary>

**Check existing series for new episodes** is probably off, so the schedule only adds new series. Turn it on and click **Save schedule** again.

</details>

<details>
<summary>Some series fail to generate</summary>

The run summary lists each failed series and its error, usually a provider timeout or bad episode data. The rest of the batch carries on.

</details>

<details>
<summary>My provider complains about too many requests (HTTP 429)</summary>

Fixed in v1.18.1, which this fork includes. A rescan now only asks the provider for series it has changed, one request at a time. The log shows how many requests each run made (`Provider episode fetches this run`).

</details>

### Playback

<details>
<summary>The media server can't see the files</summary>

The folder isn't shared with the media server. See [Share the folder with your media server](#3-share-the-folder-with-your-media-server).

</details>

<details>
<summary>The files show up but won't play</summary>

Open a `.strm` file in a text editor: it holds one link. Try it from the media server's machine with `curl -I <link>`. If that fails, **Dispatcharr URL** isn't reachable from there. Fix it, then run **Full rescan**, which rewrites every `.strm` and keeps your NFO edits.

</details>

<details>
<summary>Titles played before but fail after a few days</summary>

Emby or Jellyfin says "No compatible streams", or Channels DVR shows 404s, on titles that used to play. This is a Dispatcharr bug: it gives VOD items new IDs on every M3U refresh, so links your media server saved go stale ([Dispatcharr#961](https://github.com/Dispatcharr/Dispatcharr/issues/961)). The plugin can't work around it, because media servers only re-read `.strm` files when they rescan the library.

The fix ([Dispatcharr#1315](https://github.com/Dispatcharr/Dispatcharr/pull/1315)) is on Dispatcharr's `dev` image. Switching to it makes old links work again, using the stream ID in each link (so leave **Let Dispatcharr pick the stream** off):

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

A bug fixed in v1.5. Old folders aren't renamed: run **Delete generated movies**, then generate again. Your own files in those folders are kept.

</details>

<details>
<summary>Hand-picking titles into Emby instead of importing everything</summary>

[VodLink](https://github.com/jdfrey1/vodlink) reads this plugin's output and lets you browse your VOD and link individual titles into an Emby library. Keep **Write movie NFO files** and **Write series NFO files** on if you use it. To filter at generation time instead, use **Only these categories** and **Skip these categories**.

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
- The schedule is a `django-celery-beat` `PeriodicTask` running the `vod2mlib.scheduled_rescan` task, which creates a fresh `Plugin()` with the settings saved when you clicked Save schedule.
- The logo is generated: replace `tools/source_logo.png` and run `python3 tools/build_logo.py`.

</details>

## Credits

- **[shedunraid](https://github.com/shedunraid)** wrote the original plugin, v0.x to v1.3 ([repo](https://github.com/shedunraid/VOD2MLIB)).
- **[R3XCHRIS](https://github.com/R3XCHRIS)** maintained it from v1.4, adding scheduling and many fixes, and listed it in the [official Dispatcharr catalogue](https://github.com/Dispatcharr/Plugins/tree/main/plugins/vod2mlib).
- **[northernpowerhouse](https://github.com/northernpowerhouse)** contributed language detection.
- **[write-erase](https://github.com/write-erase/VOD2MLIB)** maintains this fork, numbered from v2.0.0.

MIT License. Full history in the [changelog](CHANGELOG.md).
