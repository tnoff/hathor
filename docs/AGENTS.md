# AGENTS.md

This file provides guidance to AI coding agents working in this repository. It documents code-internal structure that isn't covered by the user-facing docs.

For setup, test, and lint commands see [DEVELOPMENT.md](DEVELOPMENT.md). For user-facing usage (CLI, config schema, Docker, archive types) see [README.md](README.md).

## Every change ships a changelog fragment, and a code change bumps `VERSION`

Add `changelog.d/<short-slug>.md` to the PR: one paragraph in the past tense about what changed for someone running hathor (what they will see, not which functions moved). On release the workflow folds the fragments into `CHANGELOG.md` and deletes them, so never edit `CHANGELOG.md` by hand and never put two changes in one fragment.

Also bump `VERSION` (the single source of truth; `pyproject.toml` reads it) in the same PR when the change touches `hathor/`, `hathor_smoke/`, `Dockerfile` or dependencies: a patch for a `fix:`, a minor for a `feat:`. Merging a bump to `main` is what cuts the release. A change that ships nothing (docs, tests, CI) gets a fragment and no bump, and waits for the next release to be folded in. Renovate branches named `renovate/dev-*` get both from CI, so do not add them by hand. A PR without a fragment, or a code change without a bump, is not finished. See [DEVELOPMENT.md](DEVELOPMENT.md#releasing).

## Architecture

### Core Components

**`hathor/client.py` — `HathorClient`**
The central class. All podcast and episode operations go through this. Uses SQLAlchemy with a configurable connection string (defaults to in-memory SQLite for tests). Key public methods follow the pattern `{resource}_{action}` (e.g., `podcast_create`, `episode_download`, `filter_list`).

All public methods are decorated with `@run_plugins`, which invokes matching plugin functions after the method returns.

**`hathor/database/tables.py`**
Three SQLAlchemy models: `Podcast`, `PodcastEpisode`, `PodcastTitleFilter`. Each has an `as_dict(datetime_output_format)` method for serialization.

**`hathor/database/migrate.py` and `hathor/database/migrations/`**
Alembic, configured in code (no `alembic.ini`). `migrate(engine, logger)` runs in `HathorClient.__init__` on one connection, so an in memory sqlite database is migrated on the connection the client then uses (`env.py` reads it from `config.attributes['connection']`). An existing database without `alembic_version` is stamped `0001` only after `check_baseline` confirms the baseline tables and columns; otherwise it raises, because stamping a schema that is not the baseline would make later migrations fail halfway. Revisions are hand-reviewed and use `batch_alter_table`. `script.py.mako` carries the pylint pragma generated files need (alembic's `op` is a runtime proxy). See [DEVELOPMENT.md](DEVELOPMENT.md#database-migrations).

**`hathor/storage.py` — `Storage`, `LocalStorage`, `S3Storage`**
Every file the client reads or writes (episodes, artwork) goes through a `Storage`, addressed by a *key*: a posix path relative to `podcast_directory`. `Episode.file_path`, `Podcast.file_location` and `Podcast.image` hold keys. `LocalStorage` is the default and `S3Storage` (the `object_storage` option, through the `s3-client` package) keeps files in a bucket; both implement (`put_file`, `write_bytes`, `read_bytes`, `exists`, `size`, `delete`, `delete_tree`, `move`, plus the key helpers `key_from_path`, `public_key`, `canonical`, `parent_key`, `join`). Rules that are easy to break:

- **Never build a path from a row in `client.py`.** Ask the storage. A `Path(episode.file_path)` works only while the backend is the local disk.
- **An absolute key is a file elsewhere on the local disk** (a podcast made with a `file_location` outside `podcast_directory`, or rows from before keys were relative). `LocalStorage` serves it; `public_key` returns None for it, which is how `episode_index` leaves it out, and a remote backend must refuse it: `S3Storage` says it does not exist and raises when asked to store one.
- **A download is staged, tagged, stored, and only then committed** (`_episode_download_one`). The staging directory is `scratch_directory/<podcast id>` if set, else `Storage.staging_path` (for `LocalStorage` the podcast's own directory, where `put_file` finds the file already in place and does nothing). `ensure_fits` measures the free space of that staging directory, so it is the scratch disk that has to be big enough. A storage with no `staging_path` and no `scratch_directory` fails the download with a message saying so; `S3Storage` has none, and the client refuses `object_storage` without `scratch_directory` at construction.
- **`S3Storage` calls the synchronous s3-client functions only** (`from s3_client import ...`, so the `async` extra and aiohttp are not installed here). `delete` checks `exists` first because a store may answer a delete of a missing object with success, and `move` is download, upload, delete (no server side copy). A missing key is `FileNotFoundError` from `read_bytes`, `size`, `delete` and `move`, as `LocalStorage` raises it. The client's own failures are caught per episode by `_record_failure`, so an `ObjectStorageException` from an upload fails that episode and the sync carries on.
- **Index, feeds and OPML go through `Outputs`** (`hathor/storage.py`), not `Storage` directly: `LocalOutputs` writes `index_file` and `feeds_directory` atomically as before, `StoredOutputs` writes `.hathor/index.json` and `.hathor/feeds/<name>` through the storage. The client picks `StoredOutputs` when `Storage.holds_outputs` is true (`S3Storage`), refuses `index_file` and `feeds_directory` with it, and writes feeds when `feed_base_url` is set (`client.write_feeds`). `.hathor` is a dot directory like `.artwork`, so no podcast can own it. A feed file is named, never addressed by path.
- **The index asks the storage once**: `Storage.existing(keys)` returns the size of every key that holds a file, so `episode_index` is one listing of the library against a bucket (`S3Storage._listing`) instead of a HEAD per episode. `list_keys` and `location` serve the feed cleanup and the log line.
- Migration `0003` turns absolute rows into keys using the `podcast_directory` that `migrate()` is given (through `config.attributes`), and a downgrade needs the same to go back. Rows outside it, or all rows when it is unset, are left alone.

**`hathor/podcast/archive.py`**
Archive backends behind `ArchiveInterface`. Three implementations:
- `RSSManager` — parses RSS feeds via `feedparser`, downloads files via HTTP (`curl_download`)
- `YoutubeManager` — uses Google API to list videos, downloads via `yt-dlp`. Before download, calls `videos.list` to check `liveBroadcastContent` / `liveStreamingDetails.actualEndTime` / `contentDetails.duration` and defers (returns `(None, None)`) when the video is live, upcoming, or a finished live still being processed into a VOD — those return to the queue for the next sync

  The api check can miss a finished live whose VOD is not downloadable yet, so `episode_download` also maps yt-dlp's own live/premiere errors (`YOUTUBE_NOT_READY_MESSAGES`) to `EpisodeNotReady`

  YouTube's bot check (`YOUTUBE_BOT_CHECK_MESSAGE`) is deferred the same way, but logged at warning: it is the egress VPN exit being flagged, not the video, and a later sync on another exit usually gets past it. It is matched through `fold_ytdlp_message`, because production emits the typographic apostrophe (U+2019), which a plain `.lower()` substring never hits. The age gate is deliberately not matched, as retrying cannot help. With bot-check failures no longer failing the Job, a persistent one (expired cookies) shows only as the `Hathor Sync Stale` alert after 3h and the warning logs

  With `youtube_skip_shorts` set, listing also drops shorts. There is no api field for it, so `_is_short` HEADs `youtube.com/shorts/<id>`, which answers 200 for a short and a 3xx to `/watch` for anything else; any other answer (429, 5xx, a consent redirect) is `None`. It runs after the title filters, and a skipped short deliberately leaves `known_streak` alone, since it never enters `known_urls`. An unreachable player returns `None` rather than an answer, and such a video is left out of the walk's results entirely — the check only runs here, so anything stored is never re-examined, and leaving it unknown lets the next sync ask again. `YOUTUBE_SHORTS_UNKNOWN_STOP` consecutive `None`s end the walk, since nothing further can be classified either and each check costs a full timeout

  Listing reads the channel's uploads playlist via `playlistItems.list` (1 quota unit a call, against `search.list`'s 100) at `YOUTUBE_PAGE_SIZE` a page. Paging stops early on `YOUTUBE_KNOWN_STREAK_STOP` consecutive videos from the `known_urls` the client passes down, unless the client also passes `backfill` — a podcast under its `max_allowed` needs the episodes sitting *under* the known ones, which a walk that stops on them can never reach, so the streak is ignored and `max_results` (sized to the gap) ends the walk instead. Capped at `YOUTUBE_MAX_PAGES` either way. All calls go through `_execute`, which asks the google client for `YOUTUBE_NUM_RETRIES` retries (it backs off on 429/5xx/rate-limit 403s) and turns a spent quota into a `HathorException`
- `TwitchManager` — downloads past broadcasts (VODs) from a Twitch channel via the Helix API, authenticated with a client-credentials app token from `twitch_client_id`/`twitch_client_secret`. Live streams are skipped and picked up on a later sync once Twitch has finished processing the VOD.

**Size checks (`hathor/podcast/sizing.py`).** A download is measured before it starts, and `InsufficientSpace` (a subclass of `EpisodeNotReady`, so every caller that defers a not-ready episode defers this too) is raised when the peak will not fit in the free space of the directory it writes to. `curl_download` compares `content-length` before reading the body (closing the response, writing nothing); no header means no check. `YoutubeManager` and `TwitchManager` go through `ytdlp_download_checked`: `extract_info(download=False)` resolves the formats, `estimate_ytdlp_peak` sums `requested_formats` (`filesize`, else `filesize_approx`, else `tbr * 1000 / 8 * duration`; a merge counts twice since yt-dlp keeps each stream and the output on disk; any stream with no size means no estimate, never a partial sum), then `process_ie_result(info, download=True)` downloads exactly what was resolved. `_episode_download_one` logs `InsufficientSpace` at **warning** while an ordinary not-ready episode stays at debug: it is retried on every sync, and nothing else says a full disk is why an episode never arrives. A new download path should go through `ensure_fits`. The estimate is logged next to the real size (`Downloaded N bytes, estimated peak was M bytes`) so scratch space can be sized from real runs. Not done: picking a smaller format when the best one does not fit; the episode is deferred instead.

**The `proxy` setting.** `HathorClient(proxy=...)` reaches the managers (`ArchiveInterface.proxy`) and `artwork.load_image`. It is applied to exactly the calls a site can block by IP: the rss feed fetch (`fetch_feed`), rss media (`curl_download`), artwork downloads, the shorts check `_is_short`, and yt-dlp (`ArchiveInterface._proxy_options`, placed *under* `ytdlp_options` so a `proxy` there wins). Everything built on an API key stays direct: the youtube Data API, the twitch Helix and OAuth calls, and anything that is not a hathor download. Route a new `requests` call through `utils.request_proxies(self.proxy)` if it fetches from the public web, and leave it out if it is an authenticated API. The tests for the Helix calls use mocks with a fixed signature, so a `proxies` argument added by mistake fails them. A proxy url with credentials is masked by `mask_config_secrets` like any other url.

`ARCHIVE_TYPES` dict maps string keys (`'rss'`, `'youtube'`, `'twitch'`) to classes. `HathorClient._archive_manager()` instantiates the right one.

**`HathorClient.episode_index`**
Writes `index_file` (json: podcasts by name, episodes newest first, each with `path` relative to `podcast_directory`, `size` from `stat`, `content_type`, readable `filename`) for something else to serve. Only episodes whose file exists under `podcast_directory` are included. Written atomically (`LocalOutputs`: temp file in the same directory, then `os.replace`) because the reader runs concurrently, e.g. a web server in another pod sharing the volume; with `object_storage` it is the object `.hathor/index.json`, and one PUT is atomic.

**`hathor/audio/metadata.py`**
Audio tag manipulation via `mutagen`. Used by `HathorClient.__episode_download_input` to set tags after download.

**`hathor/cli.py`**
Click-based CLI exposing all `HathorClient` methods. Config is loaded via `pyaml_env` from the path described in README.md.

**`hathor/audio/cli.py`**
Separate CLI (`audio-tool`) for direct audio file tag operations.

**`hathor/output.py`**
Shared `render_output(data, as_json)` used by both CLIs. Every command result flows through it: `--json` (stored in `ctx.obj['json']`, set by each group's root command) prints raw JSON via `json.dumps`; otherwise it renders a `dappertable` table -- columns from dict keys for a list of dicts, a `key`/`value` table for a single dict, one line per item for a list of scalars, and a bare `str()` for anything else.

### Telemetry

`hathor/telemetry.py`: opt-in OTLP logs and traces from the standard `OTEL_*` variables (http/protobuf only), set up the way the discord apps do it. `setup_otlp()` runs once when the module is imported and does nothing without an endpoint: it sets the global `TracerProvider` / `LoggerProvider` (with `BatchSpanProcessor` / `BatchLogRecordProcessor` and the OTLP http exporters) and turns on `RequestsInstrumentor`. Code makes spans with `TRACER.start_as_current_span(...)` like any OpenTelemetry user (a no-op without a provider), and `HathorClient.__init__` calls `telemetry.attach(self.logger)` to add the stock `LoggingHandler` to its logger. Flush on exit is the SDK's own atexit shutdown, so there is no `close()` or flush hook of ours. Rules that are easy to break:

- **Take env variable names from `opentelemetry.sdk.environment_variables` / `opentelemetry.environment_variables`**, never write them out, and no `pylint:disable` for imports. The packages are required dependencies imported at the top like any other.
- **Masking is the custom part, and it is on the way out**: `MaskingSpanExporter` wraps the span exporter and hides credentials in urls in every attribute, status and recorded exception of every span, ours or an instrumentation's (`requests` puts the full url, query string and all, in `http.url`, and urllib3's `ConnectionError` names the path and query: `utils.mask_log_text` handles that `url: /path?query` form). `MaskingFilter` is on the log handler and gives it a copy of the record with the message and traceback masked and the extra fields dropped. A new instrumentation or a new span attribute needs no masking code of its own; do not bypass the exporter (do not add a second processor or exporter on the provider).
- **Telemetry must not fail or slow a sync**: `setup_otlp` catches whatever setting up raises and logs a warning, exports run on the SDK's background threads with a 3 second request timeout, and nothing waits on them except the SDK's shutdown as the process exits.
- **SQLAlchemy is instrumented past the instrumentor's own version cap**: `opentelemetry-instrumentation-sqlalchemy` declares `sqlalchemy < 2.1`, so on 2.1.x it logs an error and instruments nothing. `setup_otlp` passes `skip_dep_check=True` (as discord-bot does, discord-bot#1149) and `test_sql_gets_a_span_on_the_installed_sqlalchemy` runs a query and fails if no span comes out, which is the only way to notice: the failure is silent. Drop the flag once a release lifts the cap (opentelemetry-python-contrib#5118). The instrumentor wraps `sqlalchemy.ext.asyncio` whether or not an async engine exists, which needs `greenlet`, hence `SQLAlchemy[asyncio]` in `pyproject.toml`. It also patches `sqlalchemy.create_engine`, so `hathor/__init__.py` imports `telemetry` first: a module that did `from sqlalchemy import create_engine` before that keeps the unpatched function and its engine gets no statement spans (the subprocess test checks the client's own engine).
- **Renovate**: `opentelemetry-*` is one group in `renovate.json` (the sdk, exporter and instrumentation packages pin each other, so a partial bump does not resolve).
- `exit_on_sigterm()` (installed by the CLI when traces are on) turns SIGTERM into `SystemExit` so the run unwinds, ending its open spans, and exits normally, which is when the SDK sends what is queued. `SystemExit` is not an `Exception`, so those spans are not marked as errors.
- Tests (`tests/test_telemetry.py`) call `setup_otlp()` with the in-memory exporters substituted for `_span_exporter` / `_log_exporter`; OpenTelemetry only lets a provider be set once, so `reset_otel()` there puts the globals back between tests. `requests_mock` replaces `Session.send` and bypasses the instrumentation, so the `requests` tests use a local HTTP server.

### Sync failure handling

`episode_sync`, `podcast_sync` and `episode_download` isolate failures. The web sync of each podcast runs in `_episode_sync_podcast` and each download in `_episode_download_one`; both are called inside a `try/except Exception` that calls `_record_failure` (logs, **rolls the session back**, appends to a `failures` list) and carries on. The public method raises `SyncFailure` once, at the end, via `_raise_failures`. Raising only after the decorated helper returns means its plugin hooks still run. The private helpers take `failures`; `None` makes `_record_failure` re-raise, i.e. the old fail-fast behaviour. Error text goes through `utils.scrub_error` (URL query strings may hold credentials). Query objects are materialized with `list()` before iterating, since a rollback must not happen under a live cursor. Deletes (`__episode_delete_file_input`) are not isolated.

### Feeds

`hathor/feeds.py` only builds XML (`build_feed`, `build_opml`; ElementTree, hence the `nosec B405`: it never parses). `episode_index` collects richer episode data in the same pass as the index and, with `feeds_directory` set, `_write_feeds` writes `<slug>.xml` per podcast plus `podcasts.opml` atomically and deletes `.xml`/`.opml` files it did not write. `_feed_filenames` resolves slug collisions (`-<id>`) once, and that same name is passed to `build_feed` for the self link; compute it in two places and a renamed feed advertises the wrong URL. guids are `hathor-<podcast_id>-<episode_id>`, never the URL. Text goes through `xml_text` because descriptions come from the web and a single control character breaks the whole feed. Tests parse the output with `feedparser`, which is what a podcast app is. `feeds_directory` without `feed_base_url` fails at the end of `__init__` (so `__del__` has what it needs).

### Podcast artwork

`podcast_update(image=..., remove_image=...)`. `hathor/artwork.py` (`load_image`) reads a url or file and trusts only the magic bytes (`image_extension`), capped at `MAX_IMAGE_BYTES`, then `_decode`s it with Pillow: a full decode (so a corrupt file is refused), a `MAX_IMAGE_PIXELS` check before the bitmap is allocated (Pillow's own decompression bomb warning is turned into a refusal too), and a shrink to `MAX_IMAGE_SIDE` only when larger (smaller images are returned byte for byte; the extension can change on a shrink, which `podcast_update` already handles by removing the old file); it runs *before* `podcast_update` mutates anything, so a refused image leaves everything as it was. The file lands in `<podcast_directory>/.artwork/<id>.<ext>` and `Podcast.image` holds the path relative to `podcast_directory` (so a remounted volume still resolves); `_image_path` only returns a file that exists inside that directory, which keeps a hand-edited `../x` from being copied into the served feeds. The old file is removed after the commit. `episode_index` resolves it per podcast (`image_source`), `_feed_images` names the served copy with a hash of the content (a changed image must be a new url, since apps cache artwork by url), and `_write_feeds` copies it if not already there and passes `image_url` to `build_feed`, which writes `itunes:image` and `image` together. The cleanup pass removes files with `artwork.IMAGE_EXTENSIONS` suffixes as well as `.xml`/`.opml`, so a replaced or removed image copy goes. Error text goes through `utils.scrub_error`/`mask_url_secrets` because signed image urls carry tokens. The column was added by the first real Alembic revision, `0002`.

### Logging and masking

`utils.setup_logger` gives its handlers a `MaskingFormatter`, which runs `mask_log_text` over the *finished* line (message with its %-args and any traceback, so an exception's text is covered too). `mask_log_text` finds every `scheme://...` in the text: http(s) goes through `mask_url_secrets`, anything else (a database connection string) loses only its password. This exists because DEBUG logs print feed and episode URLs and a private Patreon feed has its key in `?auth=`; hathor's `--json`/table output is masked separately by `mask_config_secrets`. A logger handed to `HathorClient(logger=...)` bypasses it, and anything new that logs a secret outside a URL (a bare token) needs masking at the call site. Progress lines are INFO: `Syncing episodes of podcast N (name)` / `Podcast N (name): X new episodes` in `__episode_sync_cluders` and `Downloading episode N of podcast P (name): title` in `_episode_download_one`; keep URLs out of them. Tests: `tests/test_log_masking.py` includes a client run at DEBUG that asserts neither a feed key nor an episode-url token reaches the log file.

### Smoke test

`hathor_smoke/` is a separate top-level package, shipped in the same wheel and image, whose `hathor-smoke` command (`hathor_smoke.cli:cli`) checks a deployed server from the outside. `hathor_smoke/checks.py` holds the checks, `cli.py` the click command, `exc.py` `SmokeFailure`. It is a client of what `episode_index` writes and nginx serves, so it breaks if either changes shape: `tests/smoke/test_smoke.py` builds its fixture with the real client (`episode_index`, feeds and all) and serves it from a `requests_mock` that behaves like the deployed nginx config (token prefix only, range requests, per directory content types), so a change to the index or the feeds fails here instead of in production. Rules that are easy to break:

- **The package never imports `hathor`, and `hathor` never imports it** (`tests/smoke/test_boundary.py` checks both, and that importing the command loads nothing from `hathor`). Only the tests may build a `HathorClient`, to make the fixture. This is the point of the split: building a client runs the Alembic migrations, so a smoke run on a new image could migrate the production database before the sync does, and importing `hathor` sets up telemetry. The smoke test only does HTTP GETs.
- **The url token never leaves `Smoke.scrub`.** Every message goes through it, `requests` errors included (they name the whole url). Do not print a url, a response body or an exception without it. The token is the whole of the server's authentication.
- **A new check** is a function `(smoke, state) -> detail` in `checks.py` that raises `SmokeFailure` (or lets a `requests` error through) and is added to `CHECKS`. Checks do not stop each other; one that needs the index calls `index_of(state)`, which fails with a clear message when the index check did not pass.
- **XML is counted or fed to `feedparser`, never parsed with ElementTree**: that needs a bandit suppression, and the feeds are the real check anyway.
- `WRONG_SEGMENT` is not called a token because bandit's B105 flags any constant with that name.
- A new package needs adding to `tox.ini` (pylint, bandit, `--cov`) and to the image-input filter in `.github/workflows/ci.yml`, or a change to it is not linted or does not build the image on a PR.

### Plugin System

Place Python files in `hathor/plugins/`, or set `plugins_directory` to load them from anywhere (`_load_external_plugins`: by file path with `importlib.util`, sorted, skipping `__init__.py` and anything hidden so a mounted ConfigMap's `..data` symlinks do not load each plugin three times; an explicit directory replaces the package one; a plugin that fails to import raises `HathorException`). They are auto-discovered at client init via `load_plugins()`. See [DEVELOPMENT.md](DEVELOPMENT.md#plugins) for the function signature, naming convention, and an example.

### Test Layout

Tests mirror the package structure under `tests/`:
- `tests/podcasts/` — archive, episode, filter, and podcast client tests
- `tests/audio/` — metadata and audio CLI tests
- `tests/test_client.py`, `tests/test_cli.py`, `tests/test_utils.py` — top-level tests

Tests use an in-memory SQLite database (no connection string needed). The `pytest-mock` and `requests-mock` libraries are used for mocking external calls.

### Key Data Flow

1. `podcast_sync` → `__episode_sync_cluders` (fetches new episodes from archive) → `_podcast_download_episodes` (downloads files, respects `max_allowed`, deletes old files)
2. Episode files are named: `{date}.{normalized_title}` with extension determined by content-type
3. `prevent_deletion=True` on an episode exempts it from `max_allowed` cleanup
