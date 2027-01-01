# Changelog

All notable changes to hathor will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.32.5] - 2027-01-01

### Changed

- chore(deps): pin dependencies

## [2.32.4] - 2027-01-01

### Changed

- Run `apt-get upgrade` in the image so Debian security fixes published after the base tag was built are included.

## [2.32.3] - 2026-12-27

### Changed

- Pinned s3-client 0.6.2, which ends the span of a read of a missing object OK with `found` false instead of ERROR, so a missing key no longer counts as a failed S3 call.

## [2.32.2] - 2026-12-25

### Changed

- Bumped tnoff/s3-client to v0.6.1

## [2.32.1] - 2026-12-23

### Changed

- `hathor-server` now ends a download with `outcome` `client_timeout`, not `client_closed`, when the client took no bytes for 60 seconds, and logs "The client took no bytes for 60 seconds" instead of "The client closed". A browser that stops reading an image it asked for used to be reported as a client that hung up. It is still not an error, and the span stays unset.
- The Hathor Server Latency High alert is now Hathor Server Object Store Slow: it reads the p95 of the `s3_client` `head_object` and `get_bytes` spans instead of the `hathor.server.request` span. A request span runs until the client has taken the last byte and the ingress does not buffer, so a browser that stalled on cover images (12 to 60 seconds each, 2026-12-23, with the store answering in under 300ms) fired the alert though the server and the store were fine. The rule keeps its uid, 2s threshold and its minimum of 10 reads and 5 slow ones.

## [2.32.0] - 2026-12-23

### Changed

- `hathor-server` now records the client's `User-Agent` (cut to 256 characters) as `user_agent.original` on each `hathor.server.request` span. It is a span attribute only, not a metric label and not in the log line. The collector tags a `tnoff-smoke/` agent `traffic=smoke`, so the in-cluster smoke probes, which go to the Service and not through the ingress, can be told from podcast apps.

## [2.31.0] - 2026-12-23

### Changed

- The Hathor Sync dashboard and a new Hathor Server dashboard, with span-success, spans-absent and latency alerts for the podcast site and a span-success alert for the sync, now live in this repo's `observability/` folder and are applied to Grafana from here. `telemetry.yaml` now lists which of the two services (`hathor-server`, `hathor-sync`) emits each span. Nothing about the images or their behavior changed.
- `hathor-smoke` now sends the user agent `tnoff-smoke/hathor` on every request, so the monitoring pipeline can tell its probes apart from podcast apps in traces. The checks themselves are unchanged.

## [2.30.1] - 2026-12-23

### Changed

- `hathor-server` no longer counts a client that hangs up part way through a download as an error. A podcast app that opens an episode and drops the connection is routine, and each one made the request span an error, which was enough to fire the server error-rate alert on 2026-12-23. The span now ends with `outcome` `client_closed` and an unset status, and the log line is INFO. A read from the object store that fails part way is still `aborted` and an error.

## [2.30.0] - 2026-12-22

### Changed

- `hathor-server` now reads a `traceparent` header from the request, so when the ingress traces a request the server's `hathor.server.request` span is a child of the ingress's span and both are in one trace. A request without one, or with one that cannot be read, is a trace of its own as before.

## [2.29.0] - 2026-12-22

### Changed

- Added `hathor-server`, which serves the whole podcast site read only from the library bucket: the link page, `index.json`, the feeds and the files (GET and HEAD, `Range`, `Last-Modified`, no directory listings), all under `<base path>/<token>/` with the token as the only authentication, and a `/_health` for probes. Reads are signed with the pod's resource principal when `S3_BACKEND=oci`, so a deployment no longer needs nginx and an `rclone serve http` sidecar. Each request is a `hathor.server.request` span with the HTTP semantic convention attributes, from which request rate, latency and size can be computed.

## [2.28.2] - 2026-12-20

### Changed

- Declared in `telemetry.yaml` that its spans and logs are the `hathor-sync` service's, under the `hathor` component, and moved the test dependency on otel-contract to 0.6.0, which checks those keys. Nothing a sync does or emits changed.

## [2.28.1] - 2026-12-19

### Changed

- Installed s3-client with its `otel` extra, so the library's own `s3_client.*` spans are a declared feature of the install rather than relying on the SDK pin to bring `opentelemetry-api`.

## [2.28.0] - 2026-12-19

### Changed

- Added spans for the multi-call object store operations (`hathor.s3.move` and `hathor.s3.delete_tree`, with byte and object counts), for plugin runs (`hathor.plugin.run`) and for loading a podcast image (`hathor.artwork.load`). The individual uploads, downloads, listings and deletes are now traced by s3-client v0.6.0 (`s3_client.*` client spans, nested under these), which hathor updates to; its spans are documented in that library's own contract, so the manifest ignores the `s3_client` scope. All of hathor's are in `telemetry.yaml` and `docs/TELEMETRY.md`.

## [2.27.0] - 2026-12-18

### Changed

- Added spans for work that had none: `hathor.database.open`, `hathor.database.close` and `hathor.lease.acquire` for the database in the bucket (the lease wait is now visible), `hathor.feed.fetch` around an RSS feed fetch with its retries, and one span each for `episode index`, `storage orphans`, `podcast update-file-location` (as `hathor.cli.podcast.relocate`), `podcast delete` and `episode delete`. `hathor.archive.download` now records how it ended (`outcome`: ok, not_ready, no_space or error) and the `bytes` downloaded. All are documented in `telemetry.yaml` and `docs/TELEMETRY.md`.

## [2.26.2] - 2026-12-18

### Changed

- Renamed the three run spans so they are no longer one character away from the per-item spans: `hathor.podcast_sync`, `hathor.episode_sync` and `hathor.episode_download` are now `hathor.cli.podcast.sync`, `hathor.cli.episode.sync` and `hathor.cli.episode.download`. `hathor.cleanup`, the span around deleting episode files beyond a podcast's maximum, is now `hathor.episode.cleanup`. The step spans lose their underscores too: `hathor.broadcast_update`, `hathor.archive_download`, `hathor.tag_update` and `hathor.storage_put` are now `hathor.broadcast.update`, `hathor.archive.download`, `hathor.tag.update` and `hathor.storage.put`. `hathor.podcast.sync` and `hathor.episode.download` keep their names. Anything that queries Tempo or the span metrics by the old run span names needs the new ones; the hathor dashboard and the Hathor Telemetry Missing alert in docker-apps match both.

## [2.26.1] - 2026-12-18

### Changed

- fix(deps): update opentelemetry
- Documented how to restore an earlier database from a previous object version of the `hathor_library` bucket (the old nightly backup bucket is gone), and noted the rehearsal of finding, downloading and checking an old version.

## [2.26.0] - 2026-12-16

### Changed

- Listing and checking YouTube videos now calls the YouTube Data API directly over HTTPS instead of through google-api-python-client, which is no longer installed (a much smaller image). The api key is sent in a header rather than the URL, requests time out after 30 seconds, and the calls show up as spans like the other `requests` calls. Retries on rate limits and server errors, and the "daily quota exceeded" message, behave as before.

## [2.25.7] - 2026-12-16

### Changed

- Bumped tnoff/s3-client to v0.5.2

## [2.25.6] - 2026-12-16

### Changed

- Bumped google-api-python-client to v2.204.0

## [2.25.5] - 2026-12-16

### Changed

- Bumped yt-dlp to v2026.12.12

## [2.25.4] - 2026-12-12

### Changed

- fix(deps): update opentelemetry to v1.46.1

## [2.25.3] - 2026-12-12

### Changed

- Bumped google-api-python-client to v2.203.0

## [2.25.2] - 2026-12-12

### Changed

- Bumped sqlalchemy to v2.1.10

## [2.25.1] - 2026-12-11

### Changed

- Bumped yt-dlp to v2026.12.6

## [2.25.0] - 2026-12-09

### Changed

- Object storage can now talk to Oracle Object Storage's native API instead of an S3 endpoint: set `S3_BACKEND=oci` with `OCI_NAMESPACE`, a region and the pod's resource principal (`OCI_RESOURCE_PRINCIPAL_RPST` and `OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM`, the files an RPST sidecar writes) in place of the `AWS_*` variables, and the `object_storage` options work as before. That removes the need for an `rclone serve s3` gateway in front of the bucket, and the conditional writes that `database_in_bucket` relies on become real preconditions rather than best effort. Nothing changes without `S3_BACKEND`: the S3 settings are read as they were.

## [2.24.0] - 2026-12-09

### Changed

- With `database_in_bucket`, every upload of the database now records its SHA-256 in `.hathor/hathor.db.digest.json`, and the next writer checks the database it downloads against it. A store that answers a PUT without applying it (as a versioned bucket behind an rclone gateway did, leaving the sync reporting success for a day while the database in the bucket never changed) is now found by the next run: it fails with `DatabaseMismatch` instead of carrying on from an out-of-date database, and a command that only reads logs a warning. `hathor database accept` records the database that is in the bucket as the right one once the cause has been dealt with, and `hathor database import` records the digest of what it imports. The first writer after the upgrade finds no note and records the database it found, so nothing needs doing on upgrade, and the bucket grant has to cover the new object.

## [2.23.0] - 2026-12-07

### Changed

- Added `database_in_bucket`: the SQLite database is kept in the bucket as `.hathor/hathor.db`, so a deployment needs no volume (tnoff/hathor#355). A command that writes takes a Kubernetes Lease (`lease`, and optionally `namespace`, `ttl_seconds`, `wait_seconds`), downloads the file, works on the local copy and uploads it when the client closes, even when the command failed part way. A command that only reads works on a snapshot, takes no lease and uploads nothing. A run that dies cannot hold the lease past its duration, and an upload is refused when the lease was lost or the object changed under it. Needs `object_storage`, and not `database_connection_string`. `hathor database import FILE [--replace]` puts a SQLite file in the bucket, to start with or to restore one, and `hathor database export FILE` downloads it.

## [2.22.0] - 2026-12-06

### Changed

- Added `hathor orphans`: lists the files in a bucket that no episode or podcast image refers to, which is what a crashed upload leaves behind, and `--delete` removes them. Files newer than `--min-age-hours` (24) are left alone because a running sync may not have saved their row yet, and `--delete` refuses to run when the database refers to no file at all. Bucket storage only.

## [2.21.0] - 2026-12-06

### Changed

- With `object_storage`, the episode index, rss feeds and OPML are now kept in the bucket too, as objects under `.hathor/` (`.hathor/index.json` and `.hathor/feeds/`), so a server no longer needs a shared volume to read them. `index_file` and `feeds_directory` are refused with a bucket, and feeds are written when `feed_base_url` is set. The index also checks which episode files exist with one listing of the library instead of a request per episode. Local storage is unchanged.

## [2.20.0] - 2026-12-06

### Changed

- Added an optional object-storage backend: with `object_storage` (`bucket`, optional `prefix`, `endpoint` and `region`) in the config, episode files and podcast artwork are kept in a bucket of an S3-compatible store through the new `s3-client` dependency, with credentials from the environment. It needs `scratch_directory`: episodes are downloaded and tagged there, uploaded, and the row is saved last. Local storage stays the default and nothing changes without the option. Index, feeds and OPML are still local files, and existing files are not copied into a bucket.

## [2.19.0] - 2026-12-05

### Changed

- Episode files and podcast artwork are now addressed by paths relative to `podcast_directory` instead of absolute ones, so a library can be moved or remounted without breaking the database. Upgrading rewrites the existing rows once (rows outside `podcast_directory` keep their absolute path, and nothing is rewritten when `podcast_directory` is not set), and a download is now tagged before it is stored and its row saved last. A new optional `scratch_directory` setting downloads episodes somewhere else first. File access now goes through a storage interface, the groundwork for keeping the library in object storage.

## [2.18.0] - 2026-12-04

### Changed

- Added a `proxy` setting (`hathor.proxy`, for example `http://hathor-vpn:8888`) that sends rss feeds, rss episode media, podcast artwork, the youtube shorts check and yt-dlp through a proxy, while the YouTube Data API, the twitch API and everything else stay on the normal route. This lets a VPN run in its own container instead of wrapping hathor's whole network. A `proxy` inside `ytdlp_options` still wins for yt-dlp, and a proxy url with a `user:password@` is masked by `dump-config`.

## [2.17.0] - 2026-12-04

### Changed

- An episode that will not fit in the free space of the download directory is now deferred instead of filling the disk: it is skipped, keeps no file, and is tried again on the next sync, with a warning in the log. RSS episodes are measured by `Content-Length` before the body is read; YouTube and Twitch episodes are resolved first without downloading, using the size yt-dlp reports or bitrate times duration for HLS and DASH, and a merge of separate video and audio counts twice since yt-dlp keeps every stream and the output on disk. Episodes of unknown size download as before, and the log now shows the estimate next to the final size.

## [2.16.2] - 2026-12-04

### Changed

- fix(deps): update opentelemetry

## [2.16.1] - 2026-12-03

### Changed

- A YouTube download that fails with "Sign in to confirm you're not a bot" is now skipped with a warning and retried on the next sync instead of failing the whole sync job. The check is tied to the egress VPN exit, not the video, so a later run on another exit usually gets past it. The age gate ("Sign in to confirm your age") still fails the run, since retrying cannot help.

## [2.16.0] - 2026-11-27

### Changed

- Added `hathor-smoke`, a read only check of a deployed server from the outside: the page, a wrong token, a recent index, the opml, every feed against the index, and a range request on an episode file. It exits 1 if anything is wrong and never prints the url token.
- Documented how to export YouTube cookies and set `ytdlp_options.cookiefile` for age restricted and sign in only videos.

## [2.15.10] - 2026-11-26

### Changed

- Downloads now create the podcast directory when it is missing, instead of failing every episode with `FileNotFoundError`. Deleting the file of an episode whose file is already gone now clears its record instead of leaving a stale file path, so the episode can be downloaded again.

## [2.15.9] - 2026-11-24

### Changed

- Bumped yt-dlp to v2026.11.23

## [2.15.8] - 2026-11-24

### Changed

- A YouTube episode whose download fails with a live or premiere error from yt-dlp (such as "This live event has ended") is now skipped and retried on the next sync instead of failing the whole sync job. The `videos.list` liveness check can miss a finished live whose VOD is not downloadable yet, so the job failed every hour until it was.

## [2.15.7] - 2026-11-20

### Changed

- Bumped google-api-python-client to v2.202.0

## [2.15.6] - 2026-11-20

### Changed

- Bumped sqlalchemy to v2.1.9

## [2.15.5] - 2026-11-13

### Changed

- Bumped click to v8.5.1

## [2.15.4] - 2026-11-06

### Changed

- Bumped sqlalchemy to v2.1.8

## [2.15.3] - 2026-10-30

### Changed

- fix(deps): update opentelemetry

## [2.15.2] - 2026-10-30

### Changed

- Bumped yt-dlp to v2026.10.26

## [2.15.1] - 2026-10-29

### Changed

- Feed fetches retry twice, 5 seconds apart, after a timeout, a connection error or an HTTP 5xx, so a feed host that stalls once no longer fails the sync; a 4xx is never retried. The per-attempt timeout is tighter (10s connect, 30s read), `RSS_FEED_TOTAL_TIMEOUT` still caps all attempts together, and each retry is logged at WARNING (#306)

## [2.15.0] - 2026-10-28

### Added

- Opt-in OpenTelemetry export of logs and traces over OTLP/HTTP, enabled by the standard `OTEL_EXPORTER_OTLP_ENDPOINT` (and related `OTEL_*`) environment variables: a span per sync run, podcast, episode download and slow step, and the client's log records, masked like stdout. Flushed when the client closes with a short bound, never changes a sync's result, and `SIGTERM` ends open spans as failed so a run killed at its deadline shows where it was (#295)

## [2.14.4] - 2026-10-23

### Changed

- Bumped alembic to v1.20.1

## [2.14.3] - 2026-10-23

### Changed

- Bumped sqlalchemy to v2.1.6

## [2.14.2] - 2026-10-23

### Changed

- Bumped pillow to v13

## [2.14.1] - 2026-10-23

### Changed

- Bumped yt-dlp to v2026.10.21

## [2.14.0] - 2026-10-20

### Changed

- Changed the supported Python floor to 3.13 (3.11 and 3.12 dropped): tox now runs py313-py315 with pylint and bandit on 3.15, and requires-python is >=3.13

## [2.13.6] - 2026-10-18

### Fixed

- A YouTube or Twitch episode whose download failed at the merge step ("Postprocessing: Error opening input files") no longer fails the same way on every retry. yt-dlp counts a stream file it finds on disk (`.f137.mp4`, `.f140.m4a`, `.part`, `.ytdl`) as already downloaded, so one truncated by a bad first attempt was merged again each hour. Those leftovers are now deleted when the merge fails, so the next sync downloads the episode fresh. Other download failures keep their partial files so yt-dlp can resume them.
- Fetching an RSS feed also gives up when the whole download takes longer than 300 seconds. The 60 second timeout only bounds the gap between bytes, so a host sending a trickle never tripped it.

## [2.13.5] - 2026-10-16

### Changed

- Bumped validators to v0.36.0

## [2.13.4] - 2026-10-16

### Fixed

- A YouTube or Twitch download that yt-dlp fails is now reported as a failure. It was logged and then treated as "skipped", so the sync exited 0, the Job showed Complete and no alert fired, while the same episode was retried every hour. It now fails that one episode like an RSS download does: the rest still download, and the sync ends with a `SyncFailure` and a nonzero exit.

## [2.13.3] - 2026-10-16

### Changed

- chore(deps): update python docker tag to v3.15

## [2.13.2] - 2026-10-15

### Fixed

- Fetching an RSS feed gives up after 60 seconds without an answer. The feed was fetched by feedparser with no timeout, so a host that accepted the connection and then stalled left the sync hanging on that podcast forever, with the Job stuck and every podcast after it unsynced. A feed that does not answer, or answers with an HTTP error status, now fails that one podcast with a message and the sync moves on.

## [2.13.1] - 2026-10-15

### Fixed

- RSS episodes download from the feed's `enclosure` (the audio file) rather than the item's `guid`. Spreaker feeds use an API URL as the guid, which answers 404 with JSON, so every episode failed with "Unable to determine extension type". The guid is still the fallback when an item has no enclosure.
- A download that gets an HTTP error status now fails with that status instead of the misleading extension error.

## [2.13.0] - 2026-10-11

### Added

- A sync logs its progress at INFO: which podcast it is syncing and how many new episodes it found, and which episode it is downloading (by id, podcast and title; never a URL). A run that stops making progress now shows where, without turning on DEBUG.

### Security

- Log output is masked. Every URL in a log line or a traceback has its query string, fragment and `user:password@` replaced with `<hidden>`, and the password of a database connection string is hidden. DEBUG logging printed the full URL of every feed it fetched, which for a private Patreon feed includes its key (`?auth=`), and of every episode it already knew. This applies to the logger hathor builds from the `logging` section; a program passing its own `logger` to `HathorClient` keeps its own formatting. A secret in the path of a URL cannot be told apart from the rest of the path and is not hidden.

## [2.12.1] - 2026-10-10

### Fixed

- The shorts check no longer treats every answer other than a 200 as "not a short". Only the shorts player's bounce to /watch clears a video now; a 429, a 5xx or a redirect to a consent page leaves the video undecided, so it is left out of the sync and asked about again on the next one. Before, a stretch of such answers stored the shorts it covered as regular episodes, permanently.

## [2.12.0] - 2026-10-10

### Changed

- Podcast artwork is decoded in full when it is set (`podcast update --image`), which needs Pillow (new dependency), and an image larger than 1400 pixels on its longest side is shrunk to 1400 before it is stored. A feed, and a page that shows the artwork, no longer carry 3000 pixel images to a phone. A small image is stored exactly as it came; a shrunk one is written as png if it has transparency and as jpeg otherwise (so an opaque png comes out as `.jpg`). An animated gif or webp keeps only its first frame when it is shrunk. A corrupt or truncated file with valid magic bytes, and a small file that decodes to more than 50 million pixels, are now refused instead of stored. Artwork stored by 2.11.0 is not touched; set it again, pointing `--image` at its own stored file, to shrink it.

## [2.11.0] - 2026-10-09

### Added

- Podcast artwork. `hathor podcast update <id> --image <url-or-file>` reads an image once and stores it under `podcast_directory` (`.artwork/<id>.<ext>`), so a source URL that expires no longer matters; `--remove-image` removes it. Only a jpeg, png, gif or webp up to 5MB is accepted, judged by its bytes rather than its name or content type, and a refused image changes nothing. With `feeds_directory` set, `hathor index` copies the image next to the feeds under a name that includes a hash of its content (so a replacement is a new URL to apps that cache artwork) and adds `<itunes:image>` and `<image>` to the feed; `index.json` gains `image` per podcast. Stale copies are removed with the other feed files. Deleting a podcast deletes its image.
- Database migration `0002` adds the nullable `podcast.image` column. It runs by itself the first time a client starts on this version.

## [2.10.0] - 2026-10-09

### Added

- Database schema migrations with Alembic. The client now runs `upgrade head` when it starts instead of `create_all`, which could create missing tables but never add a column to an existing one. A new database gets every table; a database made by an earlier hathor has no `alembic_version` table, so it is checked against the baseline schema (all three tables and their columns), stamped, then upgraded, keeping its data; a database with the hathor tables but a different layout raises `HathorException` rather than being stamped. Migrations ship inside the package and render sqlite changes in batch mode. See `docs/DEVELOPMENT.md` for adding one. Copy the database file before upgrading one you care about: hathor does not do it for you.

## [2.9.2] - 2026-10-09

### Changed

- `hathor dump-config` now hides credentials, which it printed in full: any setting whose name contains `key`, `secret`, `token` or `password` (everything beneath it too), the path of `feed_base_url` (the URL token lives there; the host stays), the password in a database connection string, and the query string, fragment and `user:password@` of any URL, such as a proxy in `ytdlp_options`. Unset values still read as unset. `--show-secrets` prints everything as before. Matching is by name, so a new credential setting with an unusual name is not hidden: check the output when adding one. Only what is printed changes; the client still gets the real config.

## [2.9.1] - 2026-10-09

### Changed

- `podcast list`, `podcast show`, `podcast create`, `podcast update`, `podcast update-file-location` and `podcast delete` now hide the query string, fragment and any `user:password@` of a feed URL in `broadcast_id` when printing, since a private feed (Patreon) carries its key there. `podcast list` and `podcast show` take `--show-secrets` to print them in full. Only what is printed changes: the database, the client API and plugins still get the real value. A key placed in the URL path itself cannot be detected and is not hidden.

### Fixed

- A `HathorClient` whose `__init__` failed early (a bad config value, for example) printed `AttributeError: 'HathorClient' object has no attribute 'db_session'` from `__del__` on top of the real error, hiding it. `close()` now tolerates a client that never finished initialising.

## [2.9.0] - 2026-10-09

### Added

- `feeds_directory` and `feed_base_url` settings: `hathor index` also writes an RSS 2.0 feed (with the iTunes tags podcast apps look for) for every podcast that has episodes on disk, and a `podcasts.opml` that imports them all at once, so a podcast app such as AntennaPod can subscribe and download new episodes by itself. Item guids are `hathor-<podcast id>-<episode id>` and never depend on a URL; enclosures carry the real size and content type; file names are percent encoded and text that XML cannot carry is dropped. Feeds are written atomically and feed files no longer wanted are removed. `index.json` gains `feed` per podcast and `opml` so a page can link to them. `feeds_directory` without `feed_base_url` is an error.

## [2.8.2] - 2026-10-09

### Changed

- Bumped google-api-python-client to v2.201.0

## [2.8.1] - 2026-10-09

### Changed

- Bumped sqlalchemy to v2.1.4

## [2.8.0] - 2026-10-09

### Changed

- A failure in one podcast no longer stops the whole sync. `podcast sync`, `episode sync` and `episode download` now log and skip a podcast whose feed fails (web sync) or an episode that fails to download, carry on with the rest (including downloads and plugin hooks for the podcasts that did sync), and raise a single `SyncFailure` at the end listing every failure, so the exit code and a scheduled job's status still show the problem. Previously the first unexpected error aborted the run: a malformed feed URL skipped every podcast after it. The exception carries `failures` and `results`. The session is rolled back after each failure so one bad commit cannot break the following podcasts.
- URL query strings and fragments are removed from error text in logs and in `SyncFailure`, since a private feed URL carries its key there.

## [2.7.0] - 2026-10-08

### Added

- `plugins_directory` setting: load plugins from any directory instead of the package's own `hathor/plugins/`, so a container can mount them (for example from a Kubernetes ConfigMap) without baking them into the image or mounting into a Python-version-specific `site-packages` path. Plugins load by file path, in sorted order; `__init__.py` and hidden files and directories are skipped (a mounted ConfigMap holds each file three times); an explicit directory replaces the package one; what is loaded is logged, a missing or empty directory warns, and a plugin that fails to import raises `HathorException` naming the file. Default behaviour is unchanged.

## [2.6.1] - 2026-10-08

### Fixed

- `hathor index` wrote `index.json` with mode `0600`: the atomic write goes through a temp file, which is created `0600`, and the rename kept it. Anything reading the index as another user, such as a web server sharing the volume, got a 403. The index (and `utils.write_file_atomic` generally) is now written `0644`.

## [2.6.0] - 2026-10-07

### Added

- `hathor index` writes a json index of every episode file under `podcast_directory` to the new `index_file` setting, grouped by podcast with the newest episodes first, each with its relative path, size, content type and a readable file name. The file is replaced atomically. Supports `--dry-run`.

## [2.5.2] - 2026-10-07

### Changed

- Bumped google-api-python-client to v2.200.0

## [2.5.1] - 2026-10-07

### Changed

- Bumped sqlalchemy to v2.1.3

## [2.5.0] - 2026-09-24

### Changed

- Both `hathor` and `audio-tool` now print a formatted table by default instead of raw JSON, using a new shared `dappertable`-backed renderer: a list of records becomes a table keyed on the record's fields, a single record becomes a key/value table, and a list of ids or similar prints one per line. Pass `--json` before the subcommand (e.g. `hathor --json podcast list`) to get the old raw JSON output back for scripting.

## [2.4.4] - 2026-09-18

### Changed

- Bumped sqlalchemy to v2.0.54

## [2.4.3] - 2026-08-28

### Changed

- Bumped google-api-python-client to v2.199.0
- Bumped click to v8.5.0

## [2.4.2] - 2026-08-26

### Changed

- An unanswered shorts check no longer stores the video as a regular episode. The check only runs while walking a channel's listing, so anything that gets past it is never looked at again -- a stretch where the shorts player was unreachable therefore archived every short it could not classify, permanently. Such a video is now left out of the sync entirely rather than guessed at, so the next sync gets to ask again, and a run of failed checks in a row ends the walk instead of spending a full timeout on every remaining video in the channel.

## [2.4.1] - 2026-08-22

### Changed

- A podcast under its `max_allowed` now backfills instead of staying short. Youtube listing walks newest first and stops once it has seen a few episodes it already has, which is right for a podcast that is only ever gaining episodes but leaves one that has LOST them stuck: the episodes needed to fill the gap are older than the ones still stored, so the walk turns back before it ever reaches them. Deleting episodes, or turning on a setting that filters some out, could strand a podcast under its limit for good. A sync now measures the gap and asks the listing to walk past what it knows, stopping as soon as the gap is filled.

## [2.4.0] - 2026-08-22

### Changed

- Youtube podcasts can now leave shorts out of a sync, with the new `youtube_skip_shorts` setting (off by default, so nothing changes for existing configs). Shorts live in a channel's uploads playlist alongside everything else and the data api has no field that marks one, so hathor asks the shorts player, which answers 200 for a real short and redirects anything else to /watch. The check costs no api quota and runs only after the title filters, so it is spent only on videos that would otherwise be stored, and a video is kept whenever the check cannot be made.

## [2.3.3] - 2026-08-21

### Changed

- Bumped yt-dlp to v2026.8.19

## [2.3.2] - 2026-08-16

### Changed

- A youtube or twitch broadcast that is not downloadable yet, because it is live, upcoming, or still being processed into a VOD, is now skipped quietly during a sync instead of being logged as "Unable to download episode". The liveness checks already held these back, but they returned the same empty result as a genuine download failure, so every sync reported an error for an episode that was only waiting on the broadcast. The episode still keeps no file and is picked up again by a later sync once the broadcast is ready.

## [2.3.1] - 2026-08-14

### Changed

- Bumped sqlalchemy to v2.0.52

## [2.3.0] - 2026-08-13

### Changed

- Youtube episode syncs now read a channel's uploads playlist through `playlistItems.list` instead of `search.list`. The two return the same fields, but `search.list` costs 100 units of the 10,000 unit daily API quota per call while `playlistItems.list` costs 1. Page size is also set explicitly to 50, the maximum; the API default of 5 was spending a call on every fifth video.
- A sync now stops paging once it sees three videos in a row that are already stored, so a routine sync of a channel with nothing new costs one call instead of walking the whole back catalogue. Known videos are recognised before the title filters run, so a filter that rarely matches can no longer keep a walk going to the oldest upload.
- Paging is capped at 20 pages per sync, so no single podcast can page through an entire channel. The first sync of a very large channel may need to run more than once to reach the oldest uploads.
- Youtube API calls now ask the google client for retries, so transient 429s and rate-limit 403s back off and retry instead of failing the sync. An exhausted daily quota raises a plain "Youtube api daily quota exceeded" error rather than a raw HttpError.
- Archive managers are built once per client instead of once per episode, so a download run reuses one google API client and one twitch access token.

## [2.2.1] - 2026-08-13

### Changed

- Moving a podcast's files to a new location now works when the old and new directories are on different filesystems, or on different mount points of the same filesystem. The move used os.rename, which fails with an "Invalid cross-device link" error in both cases, the second being what two bind mounts of one drive look like inside a container.
- The new file location is written to the database only after the files have been moved, and the old directory is no longer deleted when it resolves to the same directory as the new one. A failed move used to leave the podcast pointing at the new directory while the files were still in the old one, and re-running the command from that state deleted every file it had just moved.

## [2.2.0] - 2026-08-13

### Changed

- Added a twitch archive type, for downloading a channel's past broadcasts. The broadcast ID is the channel login name, and hathor fetches past broadcasts only, leaving channel highlights and uploaded videos alone. Needs a twitch_client_id and twitch_client_secret from a registered twitch application.
- A broadcast that is still live, or one twitch has not finished processing into a VOD, is skipped and retried on the next sync, so a partial stream is never downloaded.

## [2.1.19] - 2026-08-12

### Changed

- Youtube downloads are now paced by default (sleep_requests, sleep_interval, max_sleep_interval). Downloading a backlog back to back was returning HTTP 429 and then the "Sign in to confirm you're not a bot" page, after which nothing would download.
- Added a ytdlp_options setting, merged over hathor's own yt-dlp options, so the pacing can be tuned and anything else yt-dlp accepts (a proxy, a different format) can be set. The output template and logger stay under hathor's control.

## [2.1.18] - 2026-08-11

### Changed

- Added ffmpeg to the docker image. Youtube serves most formats as separate video and audio streams, and yt-dlp aborts the download rather than degrading when it has nothing to merge them with, so youtube archives could not be downloaded from the image at all.
- Added the deno javascript runtime to the docker image so yt-dlp can solve youtube's JS challenges (EJS). Without a runtime yt-dlp warns that some formats may be missing and drops the formats behind a challenge.

## [2.1.17] - 2026-07-31

### Changed

- Bumped feedparser to v6.0.14

## [2.1.16] - 2026-07-10

### Changed

- Bumped yt-dlp to v2026.7.4

## [2.1.15] - 2026-07-04

### Changed

- Bumped sqlalchemy to v2.0.51

## [2.1.14] - 2026-07-04

### Changed

- Bumped google-api-python-client to v2.198.0

## [2.1.13] - 2026-07-04

### Changed

- Bumped mutagen to v1.48.1

## [2.1.12] - 2026-07-04

### Changed

- Bumped yt-dlp to v2026.6.9

## [2.1.11] - 2026-06-28

### Changed

- Bumped click to v8.4.2

## [2.1.10] - 2026-05-30

### Changed

- Bumped google-api-python-client to v2.197.0

## [2.1.9] - 2026-05-25

### Changed

- Bumped sqlalchemy to v2.0.50

## [2.1.8] - 2026-05-23

### Changed

- Bumped click to v8.4.1

## [2.1.7] - 2026-05-18

### Fixed

- YouTube live broadcasts that have just ended are now deferred until their VOD is fully processed, so `yt-dlp` no longer downloads an audio-only artifact from the still-live HLS manifest. The episode is retried on the next sync.

### Changed

- `yt-dlp` format selector for YouTube downloads now prefers h264 (AVC) video with AAC audio, falling back to VP9, then any video+audio mux, then any single stream. This avoids AV1 — which is broadly available on YouTube but still trips up many playback stacks (Linux VLC hardware decode, smart TVs, Plex/Jellyfin transcoders, older browsers).

## [2.1.6] - 2026-05-18

### Changed

- Bumped click to v8.4.0

## [2.1.5] - 2026-05-15

### Changed

- Bumped requests to v2.34.2

## [2.1.4] - 2026-05-14

### Changed

- Bumped requests to v2.34.1

## [2.1.3] - 2026-05-12

### Changed

- Bumped requests to v2.34.0

## [2.1.2] - 2026-05-10

### Added
- GitLab Release is now published automatically on each new tag, with release notes pulled from the matching CHANGELOG section
- Renovate MRs now bump CHANGELOG.md alongside VERSION via the shared bump-version template's BUMP_CHANGELOG option

### Changed
- Source tarballs attached to GitLab Releases now contain only the runnable package plus install metadata (`LICENSE.rst`, `pyproject.toml`, `VERSION`); tests, CI configs, Dockerfile, and top-level docs are excluded via `.gitattributes`
