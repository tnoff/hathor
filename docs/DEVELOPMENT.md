# Development

## Setup

Clone the repo and install in editable mode with the `test` extra (there is
no `requirements.txt`; dev dependencies are declared in `pyproject.toml`'s
`[project.optional-dependencies] test`, the same source `tox.ini` installs
from):

```bash
git clone https://github.com/tnoff/hathor.git
cd hathor
pip install -e ".[test]"
```

## Running Tests

Run the full test suite with linting and coverage via tox:

```bash
tox
```

Run tests only (no lint):

```bash
pytest --cov=hathor --cov=hathor_smoke --cov-report=html --cov-fail-under=98 tests/
```

Run a single test file:

```bash
pytest tests/podcasts/test_archive.py
```

Run a single test:

```bash
pytest tests/podcasts/test_archive.py::TestClassName::test_method_name
```

## Linting

Matches what `tox` runs under its `py315` factor (`tox.ini`) -- pylint,
tests-pylint, and a bandit security scan, all excluding `hathor/plugins/`:

```bash
pylint --ignore=plugins hathor/ hathor_smoke/
pylint --rcfile .pylintrc.test tests/
bandit -r hathor/ hathor_smoke/ --exclude hathor/plugins
```

## Database migrations

The schema is managed with Alembic. The scripts live in `hathor/database/migrations/versions/` and
ship in the wheel; `hathor/database/migrate.py` runs them from `HathorClient.__init__` (there is no
`alembic.ini`, and no `alembic` CLI setup: configuration is built in code).

To change the schema, edit the models in `hathor/database/tables.py`, then add a revision. With a
scratch database at the current head:

```bash
python - <<'PY'
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from hathor.database.migrate import MIGRATIONS_DIRECTORY, migrate
import logging

engine = create_engine('sqlite:////tmp/scratch.db')
migrate(engine, logging.getLogger())
config = Config()
config.set_main_option('script_location', str(MIGRATIONS_DIRECTORY))
with engine.begin() as connection:
    config.attributes['connection'] = connection
    command.revision(config, 'what changed', autogenerate=True, rev_id='0002')
PY
```

Read the generated file before keeping it: autogenerate misses renames and constraint changes. Use
`op.batch_alter_table` for anything that alters a table, since sqlite cannot `ALTER` most things. The
`test_migrations_match_models` test fails when the models and migrations disagree, and a new
revision needs a test with real data in the table it changes. Never edit a revision that has been
released; add a new one.

A revision that has to rewrite data using configuration reads it from `config.attributes`, which
`migrate()` fills (`podcast_directory`, `logger`; `0003` is the example), and its test seeds rows at
the previous revision with `upgrade_to` before calling `migrate`.

An unversioned database (made before migrations existed) is only stamped at `0001` if it has the
baseline tables and columns, so `BASELINE_COLUMNS` in `migrate.py` must never change.

## Plugins

Plugins can be added for most functions in the hathor client.

Any plugins will have to be written in python and be placed in the
``hathor/plugins/`` directory, or in the directory named by the
``plugins_directory`` setting (see [Plugins outside the package](#plugins-outside-the-package)).

Plugins should be named after the function you want them to run after,
for example if the plugin function is named "episode_download", it will be
run after the episode_download client function is complete.

Plugin functions should take 4 arguments: the first being the hathor client
(self), the second being the result of the original client function, and the next being the `*args` and `**kwargs` the original function was called with.

Plugins should also return a result, that will be treated as the result of the
client function.

Take the following plugin function for example:

```python
# the following is in hathor/plugins/fix_title.py
from hathor.database.tables import PodcastEpisode

def episode_download(self, results, *args, **kwargs):
    for episode in results:
        if episode['podcast_id'] in [2, 3, 5]:
            episode['title'] = 'some fancy title'
            episode_obj = self.db_session.get(PodcastEpisode, episode['id'])
            episode_obj.title = 'some fancy title'
            self.db_session.commit()
    return results
```

This will change the title of new episodes for certain podcasts. Note that for the change
to be permanent, you'll have to change the episodes in the database.

### Plugins outside the package

``hathor/plugins/`` is inside the installed package, which is awkward when hathor runs from a
container image: the files would have to be baked into the image or mounted into a
version-specific ``site-packages`` path, and a mount at the wrong path silently loads
nothing. Set ``plugins_directory`` in the ``hathor`` section of the config to load plugins from
any directory instead, such as a volume or a mounted Kubernetes ConfigMap:

```yaml
hathor:
  plugins_directory: /plugins
```

- Every ``.py`` file under the directory is loaded, recursively and in sorted order, and every
  function in it is registered under its name, exactly as for ``hathor/plugins/``. ``__init__.py``
  and hidden files and directories are skipped. The hidden-path rule matters for a mounted
  ConfigMap, which holds each file three times (the file, a ``..data`` symlink and a timestamped
  ``..2026_...`` directory); without it every plugin's hook would run three times.
- An explicit ``plugins_directory`` **replaces** ``hathor/plugins/`` rather than adding to it, so
  a plugin is never loaded twice.
- What is loaded is logged at INFO (``Loaded plugin x.py: episode_list``). A directory that does
  not exist, or has no plugin functions, logs a WARNING and loads nothing.
- A plugin that fails to import (a syntax error, a missing module) raises ``HathorException`` naming
  the file, instead of being skipped, so a broken deployment is loud rather than quietly running
  without its plugin.
- The hook name is the **client method name**, private ones included (a method named
  ``__episode_sync_cluders`` is hooked by a function of that name). A rename inside hathor
  silently stops the plugin, so keep an eye on plugins when upgrading.

## Docker build

```bash
docker build -t hathor .
```

Built and scanned on every PR that touches an image input (`Dockerfile`,
`pyproject.toml`, `hathor/`, `hathor_smoke/`) via the shared `tnoff/github-workflows`
`docker-build-check.yml`. It is not pushed from CI on PRs; see Releasing.

## Releasing

Every PR that changes what ships adds a changelog fragment, `changelog.d/<short-slug>.md`: one paragraph, past
tense, about what changed for someone running hathor. A PR that changes `hathor/`, `hathor_smoke/`, the
`Dockerfile` or dependencies also bumps `VERSION`: patch for a `fix:`, minor for a `feat:`. A change that ships
nothing (docs, tests) has a fragment and no bump, and is folded into the changelog by the next release; a change to
CI alone has neither. Renovate's `renovate/dev-*` branches get both from the `Bump version` job, so they are not
done by hand.

`VERSION` at the repo root is the source of truth, and only a push that changes it is a release. Merging a bump to
`main` runs `.github/workflows/cd.yml`: one job folds the changelog fragments into `CHANGELOG.md`, pushes that commit
with a skip-CI marker so it starts no second run, tags it, creates the GitHub release and asks fleet-mirror to mirror
the repo. Every push to `main` is mirrored; a push that does not change `VERSION` does no release work, so a
fragment merged without a bump waits in `changelog.d/` for the next one. No package is published to PyPI.

**The image is pushed with the release, not with every merge.** When `VERSION` changed and an image input changed
too (`Dockerfile`, `pyproject.toml`, `hathor/`, `hathor_smoke/`), the same run builds the image for `linux/arm64`
(the cluster is OKE Ampere) and pushes it to OCIR as `iad.ocir.io/tnoff/hathor:<short sha>` (plus `latest`) with the
shared `docker-push-oidc.yml` (logging in with the job's GitHub OIDC identity, no stored OCIR credential), then
dispatches `bump-image-pin` with source `hathor` so docker-apps opens a PR that rewrites its pin. The image and the
version go hand in hand: a merge to `main` that changes the source without bumping `VERSION` (and a docs-only merge)
pushes no image and opens no bump PR. Since the changelog fold commit starts no run of its own, an image is never
pushed twice for the same code.

If a push failed (a registry or base image problem) there is no manual run to retry it: re-run the failed jobs of that
workflow run in the Actions tab, or push a new commit that bumps `VERSION`.

The push needs repository variables `OCI_REGISTRY`, `OCI_NAMESPACE` and `OCI_REPO_NAME`, plus
`OIDC_EXCHANGE_DOMAIN_URL` and `OIDC_EXCHANGE_CLIENT_ID`, and secrets `OIDC_EXCHANGE_CLIENT_SECRET` and
`OCI_TENANCY_OCID` (tnoff/terraform#180), alongside the `CI_APP_CLIENT_ID` / `CI_APP_PRIVATE_KEY` pair the release
already uses.

## Workflows

Three files in `.github/workflows/`, plus the fleet failure notifier:

- `ci.yml` runs on pull requests. The `CI result` job is the one the branch ruleset requires. Which jobs run
  depends on the files changed: the tests when `hathor/`, `hathor_smoke/`, `ci/`, `tests/`, `pyproject.toml`, `tox.ini`, `.pylintrc*` or
  `.github/` change; the image build when the Dockerfile, `pyproject.toml`, `hathor/` or `hathor_smoke/` change; the workflow contracts check
  when `.github/` changes. The secret scan always runs. The lists are in the `changes` job, so a new top-level
  source directory has to be added there.
  On Renovate's YouTube Data API revision PR (`.github/youtube-api-revision.txt`) two more jobs run: `youtube-contract`
  (part of `CI result`) compares Google's discovery document with `ci/youtube-api-contract.json`, and `revision-notes`
  (advisory) comments Google's changelog entries; see `docs/AGENTS.md`, YouTube.
- `cd.yml` runs on pushes to `main`: the release, the image push and docker-apps bump (when `VERSION` and an image
  input changed), the mirror, the docs, and a tox cache re-warm when `pyproject.toml` or `tox.ini` changed.
- `scheduled.yml` runs weekly, and by hand from the Actions tab. The weekly run does Renovate, branch cleanup and
  a full tox run on every interpreter (the coverage report is kept as an artifact for 30 days, and a failure
  alerts like any other). A manual run does Renovate only, unless you tick branch cleanup or set `tox` to `cache`
  (build the environments and save the cache for pull requests) or `full`.
