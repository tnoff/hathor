# Hathor

Hathor is a python package that is designed to help users download and maintain media files, focusing on podcasts.

Includes support for the following feed types:
- RSS
- Youtube


## Installation

Clone the repo from github and use pip to install:

```
git clone https://github.com/tnoff/hathor.git
pip install hathor/
```

### What Is Installed

The ``hathor`` python module will be installed, as well as 2 cli scripts:

- `hathor` — downloading and managing podcast media files
- `audio-tool` — reading and modifying metadata on audio files

## The Hathor Client

The hathor client is the main component of hathor. Using the hathor cli or hathor python
package, it is possible to create new podcast records, update them, and download the latest episodes.

You can use hathor with the command line:

    hathor podcast --help

By default, both `hathor` and `audio-tool` print a formatted table. Pass `--json`
before the subcommand for raw JSON, which is easier to pipe into other tools:

    hathor --json podcast list | jq '.[].name'

A private feed (Patreon, for example) carries its key in the feed URL's query string, so the podcast
commands print `broadcast_id` with the query string, fragment and any `user:password@` hidden
(`https://example.com/feed?<hidden>`). `podcast list` and `podcast show` take `--show-secrets` to print
it in full. Only what is printed is masked; the database and the python client still hold the real
value. A key placed in the URL's path cannot be told apart from the rest of it, so it is not hidden.

`hathor dump-config` hides credentials the same way: settings named like a credential (`key`, `secret`,
`token`, `password`), the path of `feed_base_url`, the password in a database connection string, and the
query string and `user:password@` of any URL. `--show-secrets` prints everything. It matches by name, so check
the output when you add a setting that holds a credential under an unusual name.

### Initialization and Settings

These variables can be loaded from a settings file. The default location of this settings file
is the home directory, under ``~/.hathor_config.yml``. It can also be specified on the command line
with the ``-c`` flag.

There should be two sections, `hathor` and `logging`:

```yaml
---
hathor:
  podcast_directory: /home/user/foo
  database_connection_string: sqlite:////home/user/foo.sql
  google_api_key: abc1234
  twitch_client_id: abc1234
  twitch_client_secret: xyz9876
  datetime_output_format: "%Y-%m-%d"
  plugins_directory: /plugins   # optional, load plugins from here instead of hathor/plugins/
  youtube_skip_shorts: true
  proxy: http://hathor-vpn:8888   # optional, see Egressing Through a VPN
  scratch_directory: /scratch   # optional, see Where files are kept
  object_storage:               # optional, keep files in a bucket, see Keeping files in a bucket
    bucket: my-media
    prefix: hathor
    endpoint: http://127.0.0.1:8080
  database_in_bucket:           # optional, keep the database in the bucket too, see Keeping the database in a bucket
    lease: hathor-db
  ytdlp_options:
    sleep_requests: 1
    sleep_interval: 2
    max_sleep_interval: 6
logging:
  logging_file: /home/user/foo.log
  console_logging: true
  log_level: 10
  logging_file_backup_count: 5
  logging_file_max_bytes: 102400
```

#### Where files are kept

Episode files and podcast artwork live under `podcast_directory`, and the database holds each one's
path **relative to it** (`my_show/2026-01-01.Episode_1.mp3`), so moving or remounting the library does
not break the rows. A podcast created with `--file-location` outside `podcast_directory` keeps its
absolute path, as before: it still works, but `hathor index` leaves it out, as it always has. Upgrading
rewrites the existing rows once; rows outside `podcast_directory` are left as they are, and so is
everything if `podcast_directory` is not set at that point.

A download is written and tagged first and only then put in its place, and its row is saved last, so a
failure never leaves a row pointing at a file that is not there. By default that happens in the
podcast's own directory, so nothing is copied. With `scratch_directory`, each episode is downloaded
under `<scratch_directory>/<podcast id>/` and moved into the library once it is tagged, which is the
setup for a library on another filesystem.

#### Keeping files in a bucket

With `object_storage`, episode files and podcast artwork are kept in a bucket of an S3-compatible store
(Oracle Object Storage's S3 API, MinIO, an `rclone serve s3` gateway) instead of under `podcast_directory`.
The database holds the same relative keys; they are the object names under `prefix`.

| Option | |
|---|---|
| `bucket` | required |
| `prefix` | where the library starts in the bucket (default: the top) |
| `endpoint`, `region` | optional; override `AWS_ENDPOINT_URL_S3` and `AWS_REGION` (or `OCI_ENDPOINT_URL` and `OCI_REGION` with `S3_BACKEND=oci`) |

Credentials are never in the config. They come from the environment, under the names the AWS SDKs use:
`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (or a credentials file named by
`AWS_SHARED_CREDENTIALS_FILE` and `AWS_PROFILE`), `AWS_SESSION_TOKEN`, `AWS_REGION` and
`AWS_ENDPOINT_URL_S3`. The rest, such as `AWS_MAX_ATTEMPTS`, `S3_CONNECT_TIMEOUT` and the proxy variables,
are in the [s3-client README](https://github.com/tnoff/s3-client#configuration).

On Oracle Cloud, a pod that holds a federated resource principal cannot use Oracle's S3 endpoint (it takes only
secret keys), and an `rclone serve s3` gateway in front of the bucket is one way round that. The other is to talk
to Oracle Object Storage's native API directly: set `S3_BACKEND=oci` and `OCI_NAMESPACE`, a region
(`OCI_RESOURCE_PRINCIPAL_REGION` or `OCI_REGION`), and the principal as `OCI_RESOURCE_PRINCIPAL_RPST` and
`OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM`, the files an RPST sidecar writes (or an API key as `OCI_CLI_TENANCY`,
`OCI_CLI_USER`, `OCI_CLI_FINGERPRINT` and `OCI_CLI_KEY_FILE`), in place of the `AWS_*` variables. The conditional
writes that `database_in_bucket` relies on are then real preconditions, not best effort. The variables are listed in
the s3-client README.

`scratch_directory` is required, since yt-dlp and ffmpeg need a filesystem: each episode is downloaded and
tagged there, uploaded, and then removed from scratch, and its row is saved last, so a failed upload leaves
no row pointing at nothing. `podcast_directory` is still what a podcast's default location and an absolute
`--file-location` are worked out against.

Limits of this first version: a podcast whose rows hold an absolute path (outside `podcast_directory`)
cannot be served from a bucket, so move those first; renaming or moving an episode downloads and uploads it
again, as S3 has no rename; and existing files are not copied into the bucket for you.

The index, feeds and OPML (see Episode Index) are kept in the bucket too, as objects under
`.hathor/` in the library: `.hathor/index.json` and `.hathor/feeds/`. With a bucket, `index_file` and
`feeds_directory` are refused, the index is always written, and feeds are written when `feed_base_url`
is set. Serve `<feed_base_url>/feeds/` from `.hathor/feeds/` and `<feed_base_url>/files/` from the top of
the library. The index checks which episode files exist with one listing of the library rather than a
request for each.

A sync that dies after an upload and before its row is saved leaves a file nothing refers to. `hathor orphans`
lists those, and `hathor orphans --delete` removes them. It looks at everything in the bucket except
`.hathor/`, so a replaced podcast image counts too. A file written in the last 24 hours (`--min-age-hours`) is
left alone, because a sync that is running now may not have saved its row yet, and `--delete` refuses to run when
the database refers to no file at all, since that is more likely the wrong database than a bucket of orphans.
It only works with `object_storage`.

#### Keeping the database in a bucket

With `object_storage`, `database_in_bucket` keeps the SQLite database in the bucket too, as `.hathor/hathor.db`, so a
deployment needs no volume. It is for batch runs inside a Kubernetes cluster: a sync, or a session in a toolbox pod.

| Option | |
|---|---|
| `lease` | required: the name of a `coordination.k8s.io` Lease a writer holds while it works |
| `namespace` | where the Lease lives (default: the pod's own) |
| `ttl_seconds` | how long the Lease holds without a renewal (default 600, at least 30). It is renewed every third of that while a command runs |
| `wait_seconds` | how long a writer waits for another to finish before giving up (default 300) |

A command that writes takes the Lease, downloads the database to `<scratch_directory>/.database/`, runs on that copy and, when the
client closes, uploads it if it changed and gives the Lease up. The upload also happens when the command failed part way, since a
sync saves each podcast as it goes. A command that only reads (`podcast list`, `episode list`, `index`, `orphans` and the other
listings) works on a snapshot, takes no Lease and uploads nothing, so it neither waits for a writer nor holds one up.

- A writer that is killed cannot strand the Lease: anyone may take it once its duration has passed without a renewal, and the
  database in the bucket is the last one a writer uploaded. What the killed run saved after its download is lost, and files it
  uploaded are found by `hathor orphans`.
- An upload is refused, and says so, when the Lease was lost (it could not be renewed in time, or another writer took it) or the
  object changed since the download. The second check is a best-effort `If-Match`; it is not atomic through every S3 gateway,
  which is why the Lease is the lock.
- An upload is only as good as the store's answer, and a store can say yes without applying a write (a gateway that uploads
  after it answers, a versioned bucket that keeps serving the previous version). So every upload also records the SHA-256 of the
  database it uploaded in `.hathor/hathor.db.digest.json`, and the next writer checks what it downloads against it. A mismatch
  means the last run's changes are not in the bucket: the writer stops with a `DatabaseMismatch` (so the sync fails and the usual
  alerts fire) instead of carrying on from a database that is missing them, and a command that only reads logs a warning. Once
  the cause is dealt with, `hathor database accept` records the database that is in the bucket as the right one. The first writer
  after an upgrade finds no note and records the database it found.
- The pod's ServiceAccount needs to `get`, `create` and `update` Leases in the namespace, and the bucket grant needs to cover
  `.hathor/hathor.db` and `.hathor/hathor.db.digest.json`. With a bucket that keeps object versions, an earlier database can be
  restored by copying a previous version over the current object (then `hathor database accept`).
- There is no database until one is put there: `hathor database import FILE` (SQLite's integrity check must pass; `--replace`
  overwrites one that exists) and `hathor database export FILE` download it. `database_connection_string` is refused with this
  option.

#### Restoring an earlier database

The bucket is versioned and deletes a version 14 days after it is replaced, so those versions are the only backup (the old
nightly `hathor_database_backups` bucket is gone). To go back to one:

1. Suspend the sync CronJob and let a running Job finish, so no writer holds the `hathor-db` Lease.
2. List the versions of the object `hathor_library/.hathor/hathor.db` in the `hathor_library` bucket (the key includes the
   `hathor_library/` prefix). The listing reports the same creation time for every version, so read each one's
   `Last-Modified` from a `HEAD` on its version id to tell them apart.
3. Download the one you want by version id to a file and check it: `sqlite3 FILE 'PRAGMA integrity_check'` says `ok`, and
   the row counts of `podcast` and `podcast_episode` are what you expect.
4. From the toolbox pod, `hathor database import --replace FILE`. It takes the Lease, uploads the file as a new current
   version and records its digest, so the next sync does not see a `DatabaseMismatch`. Prefer it to copying the old version over
   the object by hand, which needs a `hathor database accept` afterwards.
5. Resume the CronJob. Files the sync downloaded after the version you restored have no row any more; `hathor orphans` lists
   them and the next sync fetches episodes the restored database does not know about again.

Rehearsed on 2026-12-17 (steps 2 and 3, read only against the live bucket): 109 versions existed, from 2026-12-08 10:21 UTC to
2026-12-09 17:31 UTC. The oldest (606208 bytes, 358 episodes) and the newest (610304 bytes, 363 episodes) both passed
`PRAGMA integrity_check`, with 8 podcasts, 1 title filter and Alembic revision `0003` in each. Steps 4 and 5 were not run
against production; nothing was written to the bucket.

#### What is logged

At `log_level: 20` (INFO), a sync says which podcast it is in and what it found
(`Syncing episodes of podcast 3 (Some Show)`, `Podcast 3 (Some Show): 2 new episodes`) and which episode it
is downloading (`Downloading episode 41 of podcast 3 (Some Show): <title>`), so a run that stops making
progress shows where. `log_level: 10` (DEBUG) adds the feed and episode URLs being fetched.

Every URL in the log, tracebacks included, is masked before it is written: the query string and fragment
are replaced with `<hidden>` (a private Patreon feed carries its key there), `user:password@` is hidden,
and so is the password of a database connection string. A secret in a URL's **path** cannot be told from
the rest of the path and is not hidden. This applies to the logger hathor builds from the `logging`
section; a program that hands `HathorClient` its own `logger` gets the formatting it chose.

#### Telemetry (OpenTelemetry)

hathor can send its logs and traces to an OTLP collector. It is off unless an endpoint is set, and it is
configured with the standard `OTEL_*` environment variables, so nothing is added to the config file. They are
read once, when hathor loads, so they must be set before the process starts. With none set, behaviour is
unchanged.

| Variable | Effect |
| --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Collector base URL, such as `http://otel-collector:4318`. Turns logs and traces on |
| `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` / `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | Per signal endpoints (the full URL, `.../v1/logs`). Setting only one turns on only that signal |
| `OTEL_LOGS_EXPORTER=none` / `OTEL_TRACES_EXPORTER=none` | Turn one signal off |
| `OTEL_SDK_DISABLED=true` | Turn everything off |
| `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES` | Name the service (default `hathor`) and add resource attributes |
| `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_EXPORTER_OTLP_TIMEOUT`, `OTEL_EXPORTER_OTLP_CERTIFICATE` | Passed to the exporter as usual |

Only the OTLP over HTTP (`http/protobuf`) protocol is supported, so use the collector's HTTP port (4318),
not gRPC (4317).

**Logs.** The records of the client's logger, at the level its `logging` section sets, are exported as well as
written to stdout or the log file. They are masked the same way as that output (see
[What is logged](#what-is-logged)): URLs lose their query string, fragment and `user:password@`, in the
message and in a traceback. Nothing else on the record, such as extra fields, is exported.

**Traces.** Every `podcast sync`, `episode sync` and `episode download` run is a span (`hathor.cli.podcast.sync`,
`hathor.cli.episode.sync` and `hathor.cli.episode.download`), with a child for each
podcast (`hathor.podcast.sync`: `podcast_id`, `podcast_name`, `archive_type`, `new_episodes`) and each
episode download (`hathor.episode.download`: `episode_id`, `podcast_id`, `archive_type`), and below those
the steps that can take time: `hathor.broadcast.update` (listing a feed or channel), `hathor.archive.download`,
`hathor.tag.update` and `hathor.episode.cleanup`. Every HTTP call made with `requests` (feeds, artwork, the YouTube Data API and the
Twitch checks) is a span too, from the standard `opentelemetry-instrumentation-requests`. A step that raises
is marked as an error with the exception recorded. Feed URLs are never span attributes, and every URL in a
span (the `requests` ones included, and the exception messages) has its query string, fragment and
`user:password@` hidden before it leaves the process. Calls made by `yt-dlp` and `feedparser`
do not use `requests`, so only the step around them is a span. Database statements are spans as well
(`opentelemetry-instrumentation-sqlalchemy`: the statement text with its parameters left as placeholders), so a
sync that finds new episodes produces a span for each query it makes. Drop the ones you do not want in the
collector.

A span is exported when it ends, so a step that is stuck forever is not visible until it does end. When the
process receives `SIGTERM` (a Kubernetes job past its `activeDeadlineSeconds`) hathor lets the run unwind, which
ends the open spans, so the step it was in is exported with how long it ran. A `SIGKILL` cannot be caught.

**Never in the way.** Exports are batched and sent from a background thread, each request limited to 3 seconds
(`OTEL_EXPORTER_OTLP_TIMEOUT` overrides it). A collector that is down, slow or misconfigured does not change a
sync's result or exit code. What is still queued is sent as the process exits, which a collector that does not
answer can delay by a few seconds (the request limit). A problem setting telemetry up is one warning and hathor
runs without it.

#### yt-dlp Options

`ytdlp_options` is passed through to yt-dlp when downloading a youtube or twitch archive.
It is merged over hathor's own options, so it can override the download format
or add anything yt-dlp accepts, for example a `proxy`. The output template and
logger are not overridable, since hathor reads the downloaded file path back out
of the result and routes yt-dlp's output through its own logger.

#### Free Space

Before downloading, hathor compares the size of an episode with the free space of the directory it
is written to, and defers the episode if it will not fit: it is skipped, keeps no file, and is tried
again on the next sync, with a warning in the log (`Deferring episode N ... needs about X MiB but only
Y MiB are free`). An RSS episode is measured by its `Content-Length`, before the body is read. A
youtube or twitch episode is resolved first without downloading, using the size yt-dlp reports or, for
HLS and DASH streams that report none, bitrate times duration. yt-dlp keeps the video, the audio and
the merged file on disk at once, so a merge counts as twice its streams. An episode whose size is not
known is downloaded as before. After a youtube or twitch download the log line `Downloaded N bytes,
estimated peak was M bytes` shows how close the estimate was.

The pacing keys shown above are the defaults. They exist because youtube rate
limits an unpaced client: downloading a backlog back to back returns `HTTP Error
429` on the first request of each video, which escalates into `Sign in to confirm
you're not a bot`, and from then on nothing downloads until the client backs off.
`sleep_requests` spaces out requests within a single extraction, while
`sleep_interval` and `max_sleep_interval` put a randomised gap in front of each
download. Raise them if you are still being throttled; lower them at your own
risk.

#### YouTube Cookies

Some videos only download for a signed in account. The usual sign is a failed
download with `Sign in to confirm your age` (age restricted videos) or `Sign in
to confirm you're not a bot`. Give yt-dlp your YouTube cookies with the
`cookiefile` option:

```yaml
hathor:
  ytdlp_options:
    cookiefile: /home/user/.hathor/youtube-cookies.txt
```

To make the file:

1. Sign in to youtube.com in a private window, so the browser does not rotate
   the session out from under the exported cookies later.
2. Export the cookies with a `cookies.txt` browser extension (for Firefox, any
   of the standard "cookies.txt" add-ons). Export while on youtube.com, in
   Netscape format.
3. Close the private window without signing out.
4. Keep only the cookies for `youtube.com`, `google.com` and `accounts.google.com`. An export normally holds cookies for
   every site you are signed in to, and the file is read on every download:
   ```bash
   umask 077
   awk -F'\t' '/^#/ && !/^#HttpOnly_/ {print; next}
               {d=$1; sub(/^#HttpOnly_/,"",d); if (d ~ /(^|\.)youtube\.com$|^\.?(accounts\.)?google\.com$/) print}' \
     ~/Downloads/cookies.txt > ~/.hathor/youtube-cookies.txt
   ```
5. Delete the original export, which still holds the other sites.

The file must start with the `# Netscape HTTP Cookie File` line, which the awk
above keeps. yt-dlp rewrites the file as it runs, and YouTube eventually
expires or rotates the session, so repeat these steps if the sign in errors come
back. Treat the file like a password: it signs in as you.

If you set `extractor_args.youtube.player_client` in `ytdlp_options`, that list
decides which clients yt-dlp tries, whether or not you are signed in. Make sure
it includes a client that can play age restricted videos while signed in, or the
cookies will not help.

#### YouTube Shorts

Shorts sit in a channel's uploads playlist next to everything else, so by default a
youtube podcast picks them up like any other video. Set `youtube_skip_shorts: true`
to leave them out of syncs.

The data API has no field that marks a video as a short, and duration is not a
reliable stand in — shorts run up to three minutes and plenty of regular uploads
are shorter than that. Hathor asks the shorts player instead: it answers `200` for
a real short and redirects anything else to `/watch`. That costs no API quota, but
it is one extra request per video that reaches the check, so the check runs only
after the title filters have had their say. A video is kept whenever the check
cannot be made, so an unreachable youtube drops nothing.

Skipped shorts are never stored as episodes, which means each sync re-checks the
ones still inside the window it walks.

### Podcast Archives

When creating a new podcast record, users will need to specify where the podcast will be downloaded
from, we call that the "archive". The following archives are supported:

- Youtube
- Twitch
- RSS Feeds

#### Google API Keys

To download podcasts from youtube, users will need a [Google API secret key](https://console.developers.google.com).

This can be placed in the settings file under `google_api_key`, or passed directly when initializing the client.

#### Twitch API Credentials

To download podcasts from twitch, users will need to register an application in the
[Twitch developer console](https://dev.twitch.tv/console/apps), which gives a client ID and a client secret.

These can be placed in the settings file under `twitch_client_id` and `twitch_client_secret`, or passed
directly when initializing the client. Hathor only reads public data, so it authenticates with the client
credentials grant and no twitch user ever has to log in.

#### Broadcast ID

The broadcast ID is the unique identifier for a podcast within its archive.

For **RSS**, the broadcast ID is the feed URL:

```
$ hathor podcast create "rss" "https://example.com/feed.rss" "podcast-name"
```

For **Youtube**, the broadcast ID is the channel ID from the channel URL. For example, given
`https://www.youtube.com/channel/UC27vDmUZpQjuJFFkUz8ujtg`, the broadcast ID is `UC27vDmUZpQjuJFFkUz8ujtg`.

You may need to use 3rd party tools to find the channel ID of a particular uploader, such as [ytlarge](https://ytlarge.com/youtube/channel-id-finder/).

Note: when a YouTube live broadcast has just ended, hathor will skip the download until YouTube finishes producing the on-demand VOD (usually minutes to a couple hours, depending on length). The episode is automatically retried on the next sync.

Note: syncing reads the channel's uploads playlist, which costs 1 unit of the
YouTube Data API's daily quota per 50 videos. Videos come back newest first, and
a sync stops paging as soon as it reaches episodes it already has, so a routine
sync of a channel with nothing new costs a single call. A sync will read at most
1000 videos of a channel's back catalogue, so the first sync of a very large
channel may need to run more than once to reach the oldest uploads.

For **Twitch**, the broadcast ID is the channel login name, the last part of the channel URL. For example, given
`https://www.twitch.tv/somechannel`, the broadcast ID is `somechannel`:

```
$ hathor podcast create "twitch" "somechannel" "podcast-name"
```

Only past broadcasts are fetched. Channel highlights and uploaded videos are left alone.

Note: a broadcast that is still live, or one that twitch has not finished processing into a VOD, is skipped
and retried on the next sync, so a partial stream is never downloaded.

Note: twitch deletes VODs on a schedule, after 7 days for most channels and 14 days for Affiliates and
Partners. Unlike the other archives, if a sync does not run inside that window the broadcast is gone before
hathor ever sees it, so twitch podcasts need syncs to run on a reliable schedule. Past broadcasts are also
usually much larger than podcast episodes, so consider setting `max_allowed` on the podcast.


### Downloading Podcasts

With an archive type and broadcast ID, create a new podcast record:

```
$ hathor podcast create "rss" "http://example.foo/rss/feed" "podcast-name"
```

Run a podcast sync to check for new episodes and download them:

```
$ hathor podcast sync
```

List episodes:

```
# Only episodes with downloaded files
$ hathor episode list --only-files
# All episodes
$ hathor episode list
```

Sync episode metadata without downloading files:

```
$ hathor episode sync
```

Download a specific episode by ID:

```
$ hathor episode download <episode-id>
```

#### Failures During a Sync

`podcast sync`, `episode sync` and `episode download` do not stop at the first problem. A podcast whose
feed is broken (or any episode that fails to download) is logged, skipped, and the rest carry on, so
one bad feed never blocks the others. Once everything else is done, a single `SyncFailure` is raised
that lists every failure, so the command still exits non-zero and a scheduled job still shows as failed:

```
SyncFailure: 1 failure(s) during sync:
  episode sync of podcast 3 (The Zach Lowe Show): HathorException: Invalid data from rss feed https://feeds.example.com/zach
```

- Web sync failures are per podcast, download failures per episode.
- Downloads still run for the podcasts that did sync, and plugin hooks still run for the ones that did.
- Query strings and fragments are removed from URLs in the recorded errors and logs, since a private
  feed URL carries its key there. (Tracebacks are only logged at DEBUG.)
- In Python, the exception carries `failures` (a list of dicts) and `results` (what did succeed, such as
  the new episodes of an `episode_sync`).

#### Max Allowed

The "max allowed" option controls how many episode files are kept at one time. For example, if
max allowed is set to 5, hathor will keep the five latest episodes and delete any older files.

```
$ hathor podcast update <podcast-id> --max-allowed 5
```

To remove the limit and keep all episodes, set it to 0:

```
$ hathor podcast update <podcast-id> --max-allowed 0
```

To prevent a specific episode from being deleted by max allowed:

```
$ hathor episode update <episode-id> True
```

#### Episode Filters

Episode filters control which episodes are added to the database and downloaded, matched against
episode titles using regexes.

```
$ hathor filter create <podcast-id> <regex-filter>
```

### Episode Index

`hathor index` writes a json index of every episode file under `podcast_directory`, for something
else to serve or render, such as a web page of download links or a podcast feed. Set where it is
written with `index_file`:

```yaml
hathor:
  podcast_directory: /data/podcasts
  index_file: /data/index.json
```

```
$ hathor index --dry-run     # print the index instead of writing it
$ hathor index
```

Podcasts are sorted by name and their episodes newest first. Each episode has its `path` relative to
`podcast_directory`, `size` in bytes, `content_type`, and a readable `filename` (`<podcast> - <date> -
<title>.<ext>`) to save it as:

```json
{
  "generated_at": "2026-10-07T12:00:00+00:00",
  "podcasts": [
    {
      "id": 1,
      "name": "My Podcast",
      "episodes": [
        {
          "id": 42,
          "title": "Episode 42",
          "date": "2026-10-05",
          "size": 31457280,
          "content_type": "audio/mpeg",
          "filename": "My Podcast - 2026-10-05 - Episode 42.mp3",
          "path": "my_podcast/2026-10-05.Episode_42.mp3"
        }
      ]
    }
  ]
}
```

Episodes with no file on disk, or a file outside `podcast_directory`, are left out with a warning. The
file is replaced atomically, so a reader never sees a half written index. Run it after
`podcast sync`.

### Podcast Feeds

A podcast app subscribes to an RSS feed, not to a web page, so `hathor index` can also write one feed per
podcast, plus an OPML file that imports all of them in a single step. Both settings are needed:

```yaml
hathor:
  podcast_directory: /data/podcasts
  index_file: /data/index.json
  feeds_directory: /data/feeds
  feed_base_url: https://example.com/hathor/some-secret-token   # where the library is served
```

`feed_base_url` is the address of the directory that holds `files/` and `feeds/`, and feeds link to the
episode files below it with absolute URLs, so it has to be what a phone can reach. Serve
`feeds_directory` at `<feed_base_url>/feeds/` and the library at `<feed_base_url>/files/`, and subscribe
to `<feed_base_url>/feeds/<podcast>.xml` (or import `<feed_base_url>/feeds/podcasts.opml`).
With `object_storage` there is no `feeds_directory`; see Keeping files in a bucket.

- Only podcasts with at least one episode on disk get a feed, and a feed lists exactly the episodes in
  the index (newest first, files that exist under `podcast_directory`).
- A feed is named after its podcast (`My_Show.xml`). Two names that reduce to the same file name get
  the podcast id added, and a name with nothing usable in it becomes `podcast-<id>.xml`.
- Each item's `guid` is `hathor-<podcast id>-<episode id>`. It never depends on the URL, so an app still
  recognises an episode after the base URL, the token or the file name changes.
- Descriptions are written as text and escaped; characters XML cannot carry are dropped, since one of
  them makes a whole feed unparseable.
- The directory belongs to hathor: each run rewrites the feeds atomically and removes any `.xml` or
  `.opml` file (and artwork image, below) it did not just write (a podcast that was deleted, or has
  nothing left on disk).
- `index.json` gains `feed` for each podcast and `opml` at the top, as paths relative to the base URL,
  for a page to link to.
- `index.json` also gains `image` for a podcast that has artwork (see below).
- Anyone holding a feed URL can fetch the episodes, so when the base URL carries a secret token (as in
  the example) treat the feed URL like a password.

#### Podcast artwork

A podcast app shows an icon for a podcast only if its feed carries one. Artwork is a property of the
podcast, like `artist_name`, and `hathor index` only reads it:

```bash
$ hathor podcast update <podcast-id> --image https://example.com/cover.jpg
$ hathor podcast update <podcast-id> --image /path/to/cover.png
$ hathor podcast update <podcast-id> --remove-image
```

- The image is read once and stored in `.artwork/<podcast id>.<ext>` under `podcast_directory`; the
  database holds that path, relative to `podcast_directory`. A source URL that expires (a signed
  Patreon image, say) stops mattering the moment it has been read.
- The bytes are checked, not the name or the content type: only a jpeg, png, gif or webp is accepted,
  at most 5MB, and it has to decode in full. An error page served with a `200`, an SVG, a truncated
  file or an oversized one is refused, and then nothing changes, the podcast's other settings and its
  previous image included. Failure messages leave out a URL's query string.
- An image over 1400 pixels on its longest side is shrunk to 1400 before it is stored (podcast apps
  ask for 1400 to 3000 square, and the larger file only makes the feed and any page slower on a phone).
  A shrunk image is written as png if it has transparency, otherwise as jpeg, so an opaque png ends up
  as `.jpg`. A smaller image is stored exactly as it came. To shrink artwork stored by an earlier
  version, point `--image` at its own file: `hathor podcast update <id> --image <podcast_directory>/.artwork/<id>.jpg`.
- `podcast_directory` must be set, since that is where the image is stored. `--image` and
  `--remove-image` together are refused. Deleting a podcast deletes its image.
- With `feeds_directory` set, `hathor index` copies each podcast's image next to the feeds as
  `<feed name>-<hash of the content>.<ext>` and adds both `<itunes:image>` (what podcast apps read) and
  the RSS 2.0 `<image>` to the feed. The hash makes a replaced image a new URL, so an app that caches
  artwork by URL fetches the new one. A podcast with no image, or whose stored file has gone, gets none.
- The server has to serve those files with image content types: nginx's `types` list must cover
  `.jpg`, `.png`, `.gif` and `.webp` for the `feeds/` location.

## The Audio Tool

`audio-tool` provides standalone commands for reading and modifying audio file metadata.

Show tags on an audio file:

```
$ audio-tool tags-show <file>
```

Update tags on an audio file (comma-separated `key=value` pairs):

```
$ audio-tool tags-update <file> "artist=My Artist,album=My Album"
```

Update the cover art on an audio file:

```
$ audio-tool picture-update <audio-file> <image-file>
```

Extract cover art from an audio file:

```
$ audio-tool picture-extract <audio-file> <output-file>
```

## Server

`hathor-server` is the whole podcast site: the link page, `index.json`, the feeds and the library's
files, read from the bucket and served read only. It replaces nginx and an `rclone serve http` sidecar
in the Kubernetes deployment. It reads with the same client hathor writes with, so on Oracle Object
Storage it signs with the pod's resource principal (`S3_BACKEND=oci`) and no key is stored.

```
$ HATHOR_TOKEN=... hathor-server --bucket hathor_library --address 0.0.0.0 --port 8080
```

Everything is under `<base path>/<token>/` (`--base-path`, `/hathor` by default), and the token is the only
authentication: any other path, a wrong token included, is a 404. The token is compared in constant time
and is never logged or put on a span.

| Path | |
|---|---|
| `<token>/` | the link page, which reads `index.json` |
| `<token>/index.json` | `.hathor/index.json`, not cached |
| `<token>/files/<key>` | the library; nothing in `.hathor/` (the database) is served |
| `<token>/feeds/<name>` | `.hathor/feeds/<name>`: the feeds (`application/rss+xml`), the opml and the artwork, not cached |
| `/_health` | 200 for probes, outside the token; not logged or traced |

- `GET` and `HEAD` only; every other verb is a 405. A path that ends in `/`, or has a `.` or `..` segment,
  is a 404: there are no directory listings.
- `Range` (one range, `bytes=a-b`, `a-` or `-n`) answers 206, and one past the end 416. `Last-Modified`
  is sent and there is no `ETag`; `If-Range` only matches the `Last-Modified` value.
- `Content-Type` of a file comes from its extension, then from what the bucket has, then
  `application/octet-stream`.
- Nothing is cached: each request is a `HEAD` and then reads of `--chunk-mib` MiB (4 by default), so
  the bytes held for one download are that much however large the file, and a feed the sync has just
  rewritten is what the next request gets. If an object is rewritten while it is being sent the
  connection is dropped, so the client sees a short body and retries rather than a corrupt file.
- A bucket that cannot be reached or read is a 502. At most `--max-connections` (64) are served at once and
  the next is a 503, since each is a thread. A client that is silent for 60 seconds is dropped. SIGTERM stops it
  with exit code 0.
- It is a plain HTTP server for a reverse proxy to sit in front of (the Kubernetes ingress), not for the
  open internet by itself.
- Telemetry (the usual `OTEL_*` variables): each request is a `hathor.server.request` span with s3-client's
  spans under it, one INFO log line (method, part of the site, status, bytes, seconds), and the metrics
  `http.server.request.duration`, `http.server.response.body.size` and `http.server.active_requests` by method,
  route and status, plus `hathor.server.rejected_connections`. The attributes are OpenTelemetry's HTTP
  conventions, `http.route` being the part of the site (`files`, `feeds`, `index`, `page`). None of it ever has
  the path, since the token is in it. The metrics are set up by `hathor-server` only; the sync sends none.

## Smoke Test

`hathor-smoke` checks a deployed server from the outside, the way a phone uses it, and exits 1 if
anything is wrong. It is read only: it never syncs, and it never touches the database or the volume,
so it is safe to run at any time, against production.

```
$ HATHOR_TOKEN=... hathor-smoke --base-url https://example.com/hathor
PASS page: 3150 bytes
PASS invalid-token: 404 for a wrong token
PASS index: 6 podcasts, 113 episodes, generated 12 minutes ago
PASS opml: 6 feeds listed
PASS feeds: 6 feeds parse and match the index
PASS file-range: episode 41 answers a range request
6/6 checks passed
```

It asks for `<base url>/<token>/`, and checks:

- the page is served as html, and a wrong token is a 404;
- `index.json` parses and is recent (`--max-index-age`, 2 hours by default: the sync rewrites it every
  hour, new episodes or not, so an old one means the sync stopped) and has episodes in it
  (`--allow-empty` for a library that has none yet);
- the opml is served with its own content type and lists a feed for every podcast;
- every feed parses and holds exactly the episodes the index lists;
- one byte of the smallest episode comes back for a range request, which is what lets a phone resume a
  download.

Every check runs even when an earlier one fails, so a run says everything that is wrong at once. The
token comes from `HATHOR_TOKEN` (or `--token`, which shows in the process list) and is never printed:
it is replaced with `<token>` in every message, an error from the network library included. A request
that gets a 502, 503 or 504, or a connection error, is retried (`--retries`), since the server restarts
on every deploy.

### Where it runs

Two probes run the same checks, so a difference between them points at where the fault is:

- **In the cluster** (docker-apps `apps/hathor/smoke-cronjob.yaml`, every 15 minutes) talks to the
  `hathor-server` Service. A pod cannot reach the public url (ingress-nginx requires PROXY protocol and
  kube-proxy bypasses the load balancer), so this covers the server and the volume but not the front door.
- **From GitHub** (`.github/workflows/smoke-public.yml`, every 15 minutes) uses the public url, so it
  also covers DNS, the TLS certificate, the load balancer and the ingress. It is started by a `workflow_dispatch` from the `smoke-public-dispatch` CronJob in the cluster (docker-apps `monitoring/public-probe-dispatcher`), because GitHub runs `schedule:` triggers only a few times a day (tnoff/docker-apps#1773); the workflow's own `schedule:` is a backup. If the dispatcher stops, `Public Probe Dispatch Stale` fires in `#smoke-tests`.
  Its `HATHOR_TOKEN` and
  `DISCORD_SMOKE_WEBHOOK_URL` secrets are written by tnoff/terraform (`infra/repos.tf`), and a failure
  posts to `#smoke-tests`.

Public passes and in-cluster fails: look behind the server. The reverse: look in front of it.

## Docker

Build the image:

```bash
docker build -t hathor .
```

Create a config file pointing to container paths:

```yaml
---
hathor:
  podcast_directory: /podcasts
  database_connection_string: sqlite:////data/hathor.sql
  google_api_key: abc1234
logging:
  logging_file: /data/hathor.log
  console_logging: true
  log_level: 20
```

Run a podcast sync, mounting your local directories:

```bash
docker run --rm \
  -v /home/user/podcasts:/podcasts \
  -v /home/user/hathor-data:/data \
  -v /home/user/hathor-config:/config \
  hathor -c /config/hathor_config.yml podcast sync
```

To use `audio-tool`, override the entrypoint:

```bash
docker run --rm \
  --entrypoint audio-tool \
  -v /home/user/podcasts:/podcasts \
  hathor tags-show /podcasts/episode.mp3
```

### Egressing Through a VPN

There are two ways to send hathor's traffic through a VPN. Pick by what has to go through it.

#### The `proxy` setting

`proxy` sends only the traffic that a site might block by IP through a proxy, and leaves everything else
on the normal route:

| Through the proxy | Direct |
|---|---|
| rss feeds, rss episode media, podcast artwork, the youtube shorts check, yt-dlp (youtube and twitch media) | the YouTube Data API, the twitch API, the database, OTLP telemetry |

```yaml
hathor:
  proxy: http://hathor-vpn:8888
```

Any proxy `requests` and yt-dlp understand will do, and a `proxy` inside `ytdlp_options` still wins for
yt-dlp. The proxy url is masked by `dump-config` and in logs when it carries a `user:password@`. This
suits a deployment where the VPN is its own container or pod: [gluetun](https://github.com/qdm12/gluetun)
has an HTTP proxy built in (`HTTPPROXY=on`, listening on 8888), so a VPN container can be shared by whatever
needs it, and hathor itself holds no tunnel, so it keeps working, and keeps reaching its other services,
when the VPN is down. Only the downloads fail then.

#### Putting the whole container in the VPN

A proxy cannot cover what is not an http request. If the YouTube Data API call that defers episodes still
live or still processing must leave through the VPN too, the simplest complete option is to put the whole
container inside a VPN container's network namespace, with gluetun and a WireGuard key:

```yaml
services:
  gluetun:
    image: docker.io/qmcgaw/gluetun:v3.41.3
    cap_add:
      - NET_ADMIN
    devices:
      - /dev/net/tun:/dev/net/tun
    environment:
      VPN_SERVICE_PROVIDER: mullvad
      VPN_TYPE: wireguard
      WIREGUARD_PRIVATE_KEY: ${WIREGUARD_PRIVATE_KEY}
      WIREGUARD_ADDRESSES: ${WIREGUARD_ADDRESSES}
      # gluetun picks one hostname per connection and holds it for the life of
      # the container. Prefer an explicit hostname list to SERVER_CITIES: a
      # multi-city list sticks to a single city (gluetun #3328), and a hostname
      # list is the only way to drop one specific exit server from rotation.
      # Check these against your gluetun version: unrecognised names are only
      # WARNed about ("are not in choices") and then silently dropped, which
      # shrinks the pool without failing anything.
      SERVER_HOSTNAMES: us-lax-wg-101,us-sjc-wg-302,us-chi-wg-201

  hathor:
    image: hathor
    # Excluded from `docker compose up`; `docker compose run` still starts it.
    profiles: ["cli"]
    network_mode: "service:gluetun"
    depends_on:
      gluetun:
        condition: service_healthy
    # Downloads land owned by this uid rather than root.
    user: "1000:1000"
    volumes:
      - /home/user/podcasts:/podcasts
      - /home/user/hathor-data:/data
      - /home/user/hathor-config:/config
    entrypoint: ["hathor", "-c", "/config/hathor_config.yml"]
```

```bash
docker compose run --rm hathor podcast sync
```

A few things worth knowing:

- The database schema is managed with Alembic migrations that ship in the package. Every
  command that creates the client brings the database up to date first: an empty database gets
  every table, and a database made by an older hathor (before migrations) is stamped as the
  baseline and then upgraded, keeping its data. A database with the hathor tables but a
  different layout is refused rather than stamped. There is no downgrade path in normal use,
  so take a copy of the database file before the first run of a release that adds a migration.
- Episode file paths are stored in the database as absolute paths. If the
  container shares a database with a non-container hathor, mount each host
  directory at the *same* absolute path inside the container — remapping the
  library under `/podcasts` will leave the database pointing at files the
  container cannot see.
- gluetun's firewall acts as a killswitch. If the tunnel drops, hathor loses
  network access rather than falling back to the default route.
- A sync that fails with `HTTP Error 403: Forbidden` on the media fetch, while
  extraction of the same video succeeds, means the exit IP has been flagged
  rather than the episode being unavailable. Remove that server from
  `SERVER_HOSTNAMES` and recreate the gluetun container to move to a new exit.

## Development

See [DEVELOPMENT.md](https://github.com/tnoff/hathor/blob/main/docs/DEVELOPMENT.md) for instructions on setting up a local dev environment, running tests, and writing plugins.
