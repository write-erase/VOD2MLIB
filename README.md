<p align="center">
  <img src="logo.png" alt="VOD to Media Library" width="200">
</p>

<h1 align="center">VOD to Media Library</h1>

<p align="center">A Dispatcharr plugin that turns your VOD catalogue into a folder of <code>.strm</code> files (with optional NFO metadata) that media servers — Jellyfin, Emby, Kodi, ChannelsDVR — can index and play.</p>

<p align="center">
  <i>v1.0.0 (fork of v1.18.1) — slug <code>vod2mlib</code></i>
</p>

> **Note on scheduled rescans.** The cron task routes via Dispatcharr's `dvr` Celery worker as a workaround for an upstream plugin-task-registration issue affecting the default prefork worker pool ([Dispatcharr#1244](https://github.com/Dispatcharr/Dispatcharr/issues/1244)). The routing is transparent — no user action required for new installs. If you originally set up your schedule on **v1.14.1 or earlier**, click `[SCHEDULE] Apply / Update` once after upgrading so the stored task picks up the new routing.

> **Plex users:** Plex does *not* play `.strm` files. Jellyfin and ChannelsDVR do. See [Plex compatibility](#plex-compatibility) below.

> **This fork.** Builds on R3XCHRIS's v1.18.1 with title cleanup and optional TMDB naming ([Naming](#naming)), an NFO title tag, removal of titles the provider dropped and an external-library skip-list ([Keeping the library in sync](#keeping-the-library-in-sync)), and the title-language features ([Language detection](#language-detection)). Every new setting is off by default. The official catalogue and upstream releases install upstream's version, without these changes. See [CHANGELOG.md](CHANGELOG.md) for details.

## Credits

- **Original author:** [shedunraid](https://github.com/shedunraid) — created v0.x–v1.3 ([upstream repo](https://github.com/shedunraid/VOD2MLIB)).
- **Fork maintainer:** [R3XCHRIS](https://github.com/R3XCHRIS) — v1.4+ adds scheduling and bug fixes. Listed in the [official Dispatcharr Plugins catalogue](https://github.com/Dispatcharr/Plugins/tree/main/plugins/vod2mlib) since v1.14.3. Upstream has been dormant since early 2026; this fork continues maintenance.
- **This fork:** [write-erase](https://github.com/write-erase/VOD2MLIB) — fork releases start at v1.0.0; changes listed in [CHANGELOG.md](CHANGELOG.md).
- MIT License.

---

## Install

1. **Map a host folder to `/VODS` in your Dispatcharr container** (see [Sharing the VODs folder](#sharing-the-vods-folder-with-media-servers) for *why* this matters and how to share with other apps).

   ```yaml
   # docker-compose.yml
   services:
     dispatcharr:
       volumes:
         - /opt/dispatcharr-vods:/VODS
   ```

2. **Install the plugin** — two options:

   - **From the official catalogue (recommended):** Dispatcharr → Plugins → **Find Plugins** → search "VOD to Media Library" → Install. Updates also surface here.
   - **Manual (this fork):** download [`vod2mlib.zip`](https://github.com/write-erase/VOD2MLIB/releases/latest/download/vod2mlib.zip) from this fork's [latest release](https://github.com/write-erase/VOD2MLIB/releases/latest), then Dispatcharr → Plugins → **Import** → upload the zip.

3. Enable the plugin from the Plugins tab.

Requires Dispatcharr **v0.24.0** or later. The auto-rescan feature additionally needs `django-celery-beat` (Dispatcharr ships with it).

---

## Sharing the VODs folder with media servers

This is the part most people get wrong on first try.

The plugin runs **inside the Dispatcharr container**. When it writes `/VODS/Movies/Aladdin (1992)/Aladdin (1992).strm`, that path exists inside the container's filesystem. For Jellyfin / ChannelsDVR / Kodi to find that file, **the same data has to be visible to them too** — either as a bind-mounted volume on the same host, or via a network share.

**Three common patterns**, pick whichever matches your setup:

### 1. Same host, both apps in Docker (recommended)

Bind-mount the same host directory into both containers. The plugin writes; the media server reads.

```yaml
services:
  dispatcharr:
    volumes:
      - /opt/dispatcharr-vods:/VODS    # plugin writes here

  jellyfin:
    volumes:
      - /opt/dispatcharr-vods:/data/vods:ro    # read-only mount
    # then in Jellyfin: Add Library → Movies → /data/vods/Movies
    #                                  Shows  → /data/vods/Series
```

`:ro` (read-only) is good practice for the consumer — guarantees Jellyfin can't accidentally modify the plugin's output.

### 2. Media server on the same host, *not* in Docker

Just point the media server at the host path directly:

```
/opt/dispatcharr-vods/Movies   # for Movies library
/opt/dispatcharr-vods/Series   # for Series library
```

Watch out for **file permissions** — the Dispatcharr container writes as its own UID (often `1000`/`dispatch`). If your media server runs under a different user, it may not be able to read the `.strm` files. Easiest fix: align UIDs, or `chmod -R a+r /opt/dispatcharr-vods`.

### 3. Media server on a different host

Export the directory over NFS/SMB from the host running Dispatcharr, mount it on the host running the media server.

```bash
# On the Dispatcharr host (Linux + NFS):
echo "/opt/dispatcharr-vods 192.168.1.0/24(ro,sync,no_subtree_check)" >> /etc/exports
sudo exportfs -ra

# On the media server host:
sudo mount -t nfs dispatcharr-host:/opt/dispatcharr-vods /mnt/vods
# ... then point Jellyfin/Plex/Emby at /mnt/vods/{Movies,Series}
```

SMB works equally well; pick whatever your stack already uses.

### One critical setting either way

The `Dispatcharr URL` in plugin settings is **baked into every `.strm` file** — it's the URL the media server's player follows when you press Play. It MUST be reachable from wherever your media server runs:

- Same host: a LAN IP works (e.g. `http://192.168.1.10:9191`).
- Different host on same LAN: still a LAN IP, just make sure routing/firewall allows it.
- Different network: a routable hostname/IP, possibly via Tailscale, VPN, or reverse proxy.

`localhost` / `127.0.0.1` will not work — your media server is a different process, possibly on a different machine. The plugin actively rejects this.

---

## Settings

The Settings tab is grouped into seven sections, listed here in the order they appear:

| Section | Field | What it does |
|---|---|---|
| **Paths & hosts** | Root Folder for Movies / Series | Paths inside the container (defaults `/VODS/Movies`, `/VODS/Series`). |
|  | Dispatcharr URL | Externally-reachable URL of Dispatcharr (not `localhost`). Baked into every `.strm`. |
| **Movies** | Batch Size | How many movies to process per click. |
|  | Generate Movie NFO Files | Write Kodi/Jellyfin metadata files for movies. |
|  | Omit `<title>` from NFO files | Leave the title out of movie and tvshow NFOs so Jellyfin/Emby take it from TMDB. Off by default. |
|  | Write detected language to NFO `<language>` tag | Applies to movies and series. Sets Jellyfin's TMDB-metadata language, not the audio language. Off by default. See [Language detection](#language-detection). |
|  | Suffix filenames with detected language | Applies to movies and series. Adds `- [Language]` so same-titled releases in different languages don't collide. Off by default. |
|  | Nest Movies by Category | Put each movie folder inside a subfolder named after its M3U category (`Unassigned/` when it has none). Off by default. |
|  | Dedupe Movies Across Categories | With nesting on, write a movie tagged with several categories under the first one only (alphabetical). Off by default. ⚠ Doesn't remove existing duplicates. |
|  | Append TMDB ID to folder names | Add a TMDB tag to movie and series folder names when the ID is known, e.g. `Cool Hand Luke (1967) {tmdb-378}/`, so media servers match exactly. Off by default. ⚠ Renames folders. |
|  | TMDB Folder Tag Format | **Plex / ChannelsDVR** `{tmdb-123}` (default) or **Jellyfin / Emby** `[tmdbid-123]`. Each server ignores the other's format. |
|  | Don't pin .strm files to a specific provider stream | Leave `?stream_id=` out of `.strm` URLs so Dispatcharr can fail over across providers. Only useful with a Dispatcharr build that has VOD failover ([#1398](https://github.com/Dispatcharr/Dispatcharr/pull/1398)). Off by default. |
|  | Category Filter (include only) | Applies to movies and series. Comma-separated **category-name** prefixes (e.g. `[EN],[FR]`, case-insensitive); only matching categories are generated. Empty = all. ⚠ Matches the category, not the title. |
|  | Category Exclude (block list) | Applies to movies and series. Category-name prefixes to skip (e.g. `FOR ADULTS,XXX`), applied after the filter. Content with no category is never excluded. |
| **Naming** | Strip provider tags from titles | Remove tags like `-TOP - `, `4K-TOP - `, `-AMZ - `, `-D+ - ` and `SHWT - ` from folder, file and NFO titles. Off by default. See [Naming](#naming). |
|  | Extra title prefixes to strip | Your own tags, comma-separated. Plain entries are case-sensitive start-of-title prefixes; `re:` entries are regular expressions removed anywhere. |
|  | Name folders from TMDB | Use TMDB's title and year for folders, files and NFO titles when a TMDB ID is known. Off by default. |
|  | TMDB API key / TMDB title language | Your free TMDB key or read-access token, and the language titles come back in (default `en-US`). |
|  | Add tag to NFO titles / Tag position | Text such as `[VOD]` before or after every movie and series title in the NFOs, plus a matching `<tag>`. Folder names don't change. |
| **Language** | Language Sync Filter (include only) | Comma-separated ISO codes (e.g. `es,en`); only titles whose detected language matches are generated. Empty = all. |
|  | Nest Movies by Detected Language | Put each movie folder inside a language subfolder, e.g. `Movies/Spanish/` (`Unknown Language/` when none is detected). Off by default. |
| **Series** | Batch Size (Series) | How many series to process per click. |
|  | Generate Series NFO Files | Write `tvshow.nfo` and per-episode `.nfo` files. |
|  | Refresh Existing Series | Re-check already-generated series for new episodes and rewrite existing episode URLs. NFO edits are kept. Turn on for scheduled rescans. |
|  | Nest Series by Category | Put each series folder inside a subfolder named after its M3U category. Off by default. |
|  | Dedupe Series Across Categories | With nesting on, write a series tagged with several categories under the first one only. Off by default. ⚠ Doesn't remove existing duplicates. |
|  | Nest Series by Detected Language | Put each series folder inside a language subfolder, e.g. `Series/Spanish/`. Off by default. |
| **Library maintenance** | Remove titles the provider dropped | After a run that saw the whole catalogue, delete files for titles and episodes no longer in it. Refuses to delete more than half a library at once. Off by default. See [Keeping the library in sync](#keeping-the-library-in-sync). |
|  | External movie / series libraries | Paths of libraries you already own. Titles found there by TMDB or IMDb ID are skipped, and the plugin's earlier copies are removed from your VOD folder. The external paths are only read. |
| **Auto-rescan schedule** | Auto-Rescan Schedule (cron) | Standard 5-field expression. Default `0 3 * * *` (daily at 03:00). |
|  | Schedule Timezone | IANA timezone for the cron (e.g. `Europe/London`). Empty = UTC. Handles daylight saving. |
|  | Scheduled Action | What the cron runs (Full rescan recommended). |

Every migration warning (⚠) means the same thing: the plugin never renames or removes existing folders in place. Turn on **Remove titles the provider dropped**, or run `[⚠ DANGER] Clean up` and Generate again.

## Actions

| Action | What it does |
|---|---|
| `[LIBRARY] Catalogue snapshot` | Counts movies and series, and lists category names for the filters. Read-only. |
| `[GENERATE] Movies` / `Series` | Writes files for the next batch. Existing files are skipped. |
| `[GENERATE] Full rescan` | Movies and series, refreshing every existing `.strm` URL. What the schedule runs. |
| `[LIBRARY] Rewrite NFO files` | A full rescan that also rewrites NFOs that differ from current settings. Asks first: hand edits are lost. |
| `[LIBRARY] Scan external libraries` | Rebuilds the external-library index. Read-only. |
| `[SCHEDULE] Show status` / `Test fire now` / `Apply / Update` / `Unschedule` | Manage the cron task. |
| `[⚠ DANGER] Clean up Movies` / `Series` | Deletes every `.strm` and `.nfo` the plugin wrote. Your own files are kept. |

## Naming

Folder names are what Plex and Channels DVR match artwork on, so provider junk in them means placeholder posters. Three tools, all off by default:

- **Strip provider tags from titles** removes leading tags the plugin didn't strip before: `-TOP - `, `-D+ - `, `-AMZ - ` (a leading dash is never part of a title), digit-led tags such as `4K-TOP - `, and a short list of known source tags (`SHWT`, `AMZ`, `NF`, `DSNP`, `HMAX`, `ATVP`, `PCOK`, `HULU`, `TOP` and a few more) when followed by ` - ` or `|`. Real titles such as `TOP GUN`, `Top Gun - Maverick`, `X-Men` and `AC-130` are left alone.
- **Extra title prefixes to strip** covers whatever your provider does that the built-in list doesn't. `VIP` strips `VIP - Title` and `VIP| Title` but not `VIPER` or `Vip Title`. `re:\s*\[MULTI\]$` removes a regex match anywhere in the title, episode names included.
- **Name folders from TMDB** goes further: when a title has a TMDB ID, the folder, file and NFO title come from TMDB itself, so `SHWT - Langer (2025)` becomes `Langer (2025)` and is no longer confused with a golf special. Get a free key from [themoviedb.org](https://www.themoviedb.org/settings/api). Each ID is fetched once and cached in a hidden `.vod2mlib/` folder inside your Movies or Series root; media servers ignore dot-folders.

All three rename folders, and the plugin never renames in place. Turn on **Remove titles the provider dropped** so the old folders are cleaned up on the next full run, or run `[⚠ DANGER] Clean up` and Generate. The same applies to leading bracket tags (`[4K] `, `(ES) `), which v1.0.0 of this fork now strips from folder names too.

Existing NFO files are never overwritten by Generate, so title changes (including the `[VOD]` tag) don't reach them on their own. `[LIBRARY] Rewrite NFO files` runs a full rescan that rewrites every NFO whose content differs from what current settings produce. Hand edits to those NFOs are lost, which is why it's a separate, confirmed action.

## Keeping the library in sync

**Remove titles the provider dropped.** With this on, a run that walked the whole catalogue deletes the `.strm` and `.nfo` files of anything no longer in it: titles your provider removed, titles a filter now excludes, titles found in an external library, and folders left behind by a naming change. Episodes are pruned too, but only inside series that were processed cleanly in that run; a series whose episode list came back empty is left untouched. Folders with your own files in them (artwork, subtitles) are kept.

It only runs when nothing was cut short: set both batch sizes to **All**, or schedule a Full rescan with batch sizes of All. If a run would delete more than half of a library it refuses and says so in the log, because a provider outage looks just like everything being removed.

**External libraries.** Point `External movie libraries` and `External series libraries` at the media you already own (mounted into the Dispatcharr container, ideally read-only). The plugin indexes TMDB and IMDb IDs from their NFO files (`<uniqueid>`, `<tmdbid>`, `<imdbid>`, `<imdb_id>`) and from `{tmdb-123}`, `[tmdbid-123]` and `{imdb-tt123}` tags in folder and file names. Those titles are skipped on Generate, and anything the plugin generated for them before is removed from the VOD folder. Series are matched as a whole show. The index is rebuilt by `[LIBRARY] Scan external libraries` and at the start of every Full rescan, and saved in `.vod2mlib/` for Generate to reuse. A path that overlaps the plugin's own output folders is refused.

## Language detection

Five settings share one detector: two under **Movies** (the NFO tag and the filename suffix, which apply to series too), two under **Language** and one under **Series**. It looks for a language prefix on the **title** (`EN - Title`, `(ES) Title`, `▪NL▪ Title`), never the M3U category. If your provider marks language in the category instead, use `Category Filter` / `Category Exclude`.

- **Write detected language to NFO `<language>` tag** — sets Jellyfin's TMDB-metadata-language preference for that item. Does *not* set the recognised audio language (that only comes from probing the real stream).
- **Suffix filenames with detected language** — appends `- [Language]` (movies) or `[Language]` (series folder) so two different-language releases of the same title don't collide on one path and silently drop one of them.
- **Language Sync Filter** — only generate titles whose detected language is in your comma-separated allow-list. Titles with no detected language are excluded once this is set.
- **Nest Movies/Series by Detected Language** — wraps output in a `Movies/Spanish/`-style subfolder per detected language (`Unknown Language/` when none detected).

**Code coverage.** The detector recognises the full ISO 639-1 set (any standard 2-letter code) plus common ISO 639-2 three-letter variants (`GER`/`DEU`, `FRE`/`FRA`, etc.) and known provider shorthand. It deliberately returns *no* language rather than guessing wrong — a missing `<language>` tag is harmless, a wrong one misleads Jellyfin.

**A handful of 2-letter codes are overridden or excluded**, based on cross-checking real IPTV catalogue titles *and* M3U category names (not just guessed):

| Prefix | Resolves to | Why |
|---|---|---|
| `SE` | Swedish (`sv`) | Deliberate override — ISO 639-1 `se` is technically Northern Sami, but this is a Sweden/Swedish market tag in every catalogue checked (Swedish titles, `SVENSKA` category). |
| `IR`, `GR`, `IL`, `AL`, `PH`, `QC`, `DK` | Persian, Greek, Hebrew, Albanian, Filipino, French, Danish | Country-style shorthand, not valid ISO 639-1 codes themselves — confirmed via matching category names (e.g. `IR - PERSIAN SUB/DUB`). |
| `NF` | *(excluded)* | Netflix — a source label, not a language. Titles are literal Netflix Originals. |
| `AS` | *(excluded)* | An "Asia" region bucket spanning Chinese/Japanese/Korean titles — not the real ISO 639-1 `as` (Assamese). |
| `IN`, `PK` | *(excluded)* | India and Pakistan both span multiple languages in real catalogues (Hindi/Punjabi/Malayalam/Tamil/... for IN; Urdu/Punjabi for PK) — no single correct guess. |
| `SC` | *(excluded)* | Incoherent across unrelated categories in every catalogue checked — not a reliable signal. |

If your provider's shorthand differs, `_LANGUAGE_CODE_MAP` / `_NON_LANGUAGE_TOKENS` in `plugin.py` are the place to adjust it — run `[LIBRARY] Catalogue snapshot` first to see your real category names.

## Workflow

**First run.** Configure paths → click `[LIBRARY] Catalogue snapshot` to verify the plugin can see your VODs → click `[GENERATE] Movies` with Batch Size 10 → spot-check the output → scale up.

**Scaling up.** Increase Batch Size, click again. Existing files are skipped, so each click only processes new ones. (If you need to refresh URLs in already-generated files — typically after changing the `Dispatcharr URL` setting — use `[GENERATE] Full rescan` instead; it rewrites all existing `.strm` while preserving your `.nfo` edits.)

**Auto-rescan.**
1. Turn ON **Refresh Existing Series**.
2. Set **Scheduled Action** to **Full rescan**. If you use **Remove titles the provider dropped**, set both batch sizes to **All** too, or the removal is skipped.
3. Click `[SCHEDULE] Apply / Update`.
4. Verify with `[SCHEDULE] Show status` — last run / total runs populate after the first cron tick.
5. Optional: click `[SCHEDULE] Test fire now` to immediately replay the scheduled action without waiting for the next cron tick.

The cron snapshots your settings at click-time. **Re-click Apply after changing any setting** to refresh the snapshot.

## Plex compatibility

Plex does **not** play `.strm` files (it can index them but the URL inside doesn't play). This is a long-standing Plex limitation — it's been an unfulfilled feature request for 5+ years.

Workable alternatives:

- **Jellyfin alongside Plex.** Jellyfin plays `.strm` natively. Run it in a container next to Plex, point both at the same library folder (see [Sharing the VODs folder](#sharing-the-vods-folder-with-media-servers) above).
- **ChannelsDVR's Personal Media** — works perfectly out of the box. Point CDVR at the Movies/Series root.
- **Kodi** — works.
- **Emby** — works.

## Troubleshooting

**"Unknown action" error in the toast.** Dispatcharr cached an old version of the plugin module. `docker restart dispatcharr` clears it. Toggling enable/disable on the plugin also forces a reload.

**The Run button drops below the action title instead of right-aligning.** That's Dispatcharr's UI flex-wrap when the description spans 2+ lines. We keep descriptions single-line to avoid this; if it happens again, the description is too long for your viewport.

**Cron task registered but didn't fire.** Check `[SCHEDULE] Show status` — `last_run` should populate after the first scheduled tick. If still `never` after the expected time:
- Verify Celery beat is running in your Dispatcharr deployment.
- Check container logs for `core.scheduling Updated periodic task 'vod2mlib.auto_rescan'`.
- Click `[SCHEDULE] Test fire now` to confirm the task itself works (proves it's a scheduling-layer issue, not a plugin issue).

**Schedule fires but no new files appear.** Most likely: `Refresh Existing Series` is OFF and your existing series already have folders, so the cron only adds *new* series. Toggle Refresh Existing ON, click Apply Schedule again to update the snapshot.

**Media server can't see the generated files at all.** The host path isn't shared with the media server's process. See [Sharing the VODs folder](#sharing-the-vods-folder-with-media-servers).

**Media server sees the files but playback fails immediately.** Open one of the `.strm` files in a text editor — it contains a single URL. Try fetching that URL from the machine running your media server (`curl -I <url>`). If that fails, the `Dispatcharr URL` setting isn't reachable from there. Fix the URL, then run `[GENERATE] Full rescan` — every existing `.strm` is rewritten with the new URL, and your `.nfo` edits are preserved. (Pre-v1.13.0 you had to `[⚠ DANGER] Clean up` then regenerate, which also wiped any user `.nfo` edits.)

**Playback worked initially but starts failing after a few days / after a Dispatcharr refresh.** (Symptom: Emby/Jellyfin reports "No compatible streams" on titles that previously played fine; CDVR reports 404s on files that worked yesterday.) Upstream Dispatcharr bug — VOD movie/episode UUIDs are regenerated on every M3U refresh, so the URLs your media server cached at library-scan time become orphaned ([Dispatcharr#961](https://github.com/Dispatcharr/Dispatcharr/issues/961)). The plugin can't fix this externally — rewriting `.strm` files doesn't help because Emby/Jellyfin only re-reads them at library-scan time, not on playback retry. The read-side fix [Dispatcharr#1315](https://github.com/Dispatcharr/Dispatcharr/pull/1315) is **merged to `dev`** (verified working in production): switch your Dispatcharr container from `:latest` to `:dev` and dead-UUID requests will resolve via the stable `stream_id` that every VOD2MLIB URL already carries.

```yaml
# docker-compose.yml
services:
  dispatcharr:
    image: ghcr.io/dispatcharr/dispatcharr:dev    # was :latest
    # ...rest of your config
```

Closed [Dispatcharr#973](https://github.com/Dispatcharr/Dispatcharr/pull/973) would be the complementary write-side root fix (preserves UUIDs across refresh instead of just tolerating the orphaning); it's stalled and needs reviving. This note will be removed once a tagged Dispatcharr release contains the fix.

**Jellyfin/Emby downloads tens of GB of images after adding a VOD library.** Not a plugin issue, but it bites hard: media servers fetch artwork for *every* item, and a large VOD library can pull 70 GB+ before you notice.

The important part is **turn off the library's *metadata downloaders*, not just its image fetchers.** Unticking image fetchers stops posters and backdrops, but **cast/crew ("people") images are fetched separately and there is currently no setting to disable them** in Jellyfin — it's a standing [feature request](https://features.jellyfin.org/posts/1646/disable-actors-metadata), and excluding a provider from the library's image fetchers [does not stop them](https://forum.jellyfin.org/t-exclude-tvdb-people-cast-crew-images). With thousands of titles, those people images are a large share of the total. Turning the *metadata downloaders* off means Jellyfin never builds a cast list for the item in the first place, so there are no people to fetch images for.

That works here because **this plugin's NFOs already carry the metadata**: title, year, genre(s), plot, rating, TMDB id, and a poster URL. So you can point Jellyfin at a VOD library with online metadata and image fetching fully off and still get a populated, artworked library — it reads what's in the `.nfo` instead of going to the internet per item. (VOD2MLIB never writes `<actor>` entries, so nothing here creates people records.)

In Jellyfin: Dashboard → Libraries → (your VOD library) → Manage Library, then untick the metadata downloaders and image fetchers. Do this **before** the first scan. If you've already been hit, delete the cached images and re-scan with them off — a routine scan won't re-fetch them, but note that a *metadata refresh* will (check the library's periodic-refresh cadence), and deleted cast images are re-fetched lazily when someone clicks a blank actor tile, [which happens even with online providers disabled](https://github.com/jellyfin/jellyfin/issues/8288). Turning the metadata downloaders off avoids that too, since no cast list is built in the first place.

**Want to browse and hand-pick VOD into Emby rather than import everything?** [VodLink](https://github.com/jdfrey1/vodlink) reads this plugin's `.strm` + `.nfo` output and lets you browse/search your VOD catalogue and link individual movies and series into an Emby library directory, instead of pointing Emby at the whole generated tree. It also runs a stream proxy that converts `HEAD` to `GET` and caches Dispatcharr session URLs, so seeking and resume behave. Emby-specific, Docker-based. Keep `Generate NFO Files` ON if you use it, since it reads those `.nfo` files. For coarser filtering at generation time, use `Category Filter` / `Category Exclude` (above).

**"All profiles at capacity" error when playing on TiviMate / Android.** Not a `.strm` issue — this is a known Dispatcharr connection-counting bug ([Dispatcharr #451](https://github.com/Dispatcharr/Dispatcharr/issues/451)). TiviMate (and similar Android players) makes multiple simultaneous Range requests to probe a file before playback; Dispatcharr counts each request as a separate provider connection, blowing through `max_streams=1` before playback even starts. The community plugin [`dispatcharr_vod_fix`](https://github.com/cedric-marcoux/dispatcharr_vod_fix) patches Dispatcharr's request handling to track slots by (client IP + content UUID) so multiple Range requests share one slot. Install it alongside this plugin if your Android clients can't play VOD content.

**Folders named `Aladdin (2026) (2026)` (duplicate year).** This was a bug in v1.4 and earlier. Fixed in v1.5+ but pre-existing duplicate-year folders aren't auto-renamed. Run `[⚠ DANGER] Clean up Movies` once to remove them, then re-run `[GENERATE] Movies` to regenerate cleanly. (Cleanup deletes only `.strm`/`.nfo` — user-added subtitles/posters survive.)

**Provider complains about too many requests (HTTP 429) during rescans.** Fixed in v1.18.1 ([#18](https://github.com/R3XCHRIS/VOD2MLIB/issues/18)). Earlier versions re-fetched every series' episode list from the provider on every rescan. Now a rescan only fetches series the provider has changed since the last fetch, one request at a time, and the run log shows how many fetches it made (`Provider episode fetches this run`).

**Generate Series fails for some series.** The summary lists the failed series names with their errors. Common causes: M3U upstream timeout, malformed episode metadata. The plugin continues with the rest of the batch.

**`localhost`/`127.0.0.1` in Dispatcharr URL.** The plugin refuses to write `.strm` with a localhost URL — your media server can't resolve it. Use the container's reachable IP/hostname.

## Development

From the repo root:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install pytest pyflakes
python3 -m pytest tests/ -v
python3 -m pyflakes plugin.py tests/
```

The tests don't need Django or a running Dispatcharr. `tests/test_helpers.py` covers the helpers in isolation; `tests/test_upstream_issues.py` also runs Generate end to end against a stand-in for Dispatcharr's VOD models and a temporary folder. 307 tests, about 2 seconds.

CI (`.github/workflows/ci.yml`) runs pyflakes, a check that `plugin.json` and `plugin.py` list the same version, settings and actions, and the tests on every pull request, on Python 3.9 and 3.13.

**Releases.** Bump the version in `plugin.py` and `plugin.json`, merge, then publish a GitHub release tagged `v<version>` on `main`. `.github/workflows/release.yml` checks the tag matches the plugin version, runs the tests, and attaches `vod2mlib.zip` (plus its SHA-256) to the release. The name has no version, so `https://github.com/write-erase/VOD2MLIB/releases/latest/download/vod2mlib.zip` always gets the newest release. To attach the zip to a release that already exists, run the workflow from the Actions tab with that tag.

The bundled logo is reproducible — replace `tools/source_logo.png` and run `python3 tools/build_logo.py` to regenerate `logo.png` at 512×512 with NEAREST resampling (preserves pixel-art crispness).

## Architecture (for contributors)

- The plugin is a single `plugin.py` declaring a `Plugin` class with `fields`, `actions`, and `run()` per Dispatcharr's plugin contract.
- `plugin.json` is the manifest the [Dispatcharr/Plugins catalogue](https://github.com/Dispatcharr/Plugins) reads. Dispatcharr's runtime reads action metadata from the Python class — the JSON is for the catalogue and pre-enable preview.
- Schedule registration uses `django-celery-beat`'s `PeriodicTask` + `CrontabSchedule`. The cron-fired task is a module-level `@shared_task` named `vod2mlib.scheduled_rescan` that constructs a fresh `Plugin()` and dispatches.
- Settings are snapshotted into the PeriodicTask's `kwargs` at Apply-time so the cron runs with deterministic config. Re-click Apply to refresh.
- Settings and actions are declared twice, in `Plugin.fields` / `Plugin.actions` and in `plugin.json`. Keep both in the same order; CI fails when they differ.
- State the plugin keeps between runs (the TMDB name cache and the external-library index) lives in a hidden `.vod2mlib/` folder in the Movies or Series root. Media servers skip dot-folders, and Clean up leaves it alone.

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for the full release history.
