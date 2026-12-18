from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from json import dumps, loads
import logging
from pathlib import Path
from sqlite3 import connect
from unittest.mock import MagicMock

from click.testing import CliRunner
import pytest
from requests import ConnectionError as RequestsConnectionError
from s3_client import ObjectStorageException

from hathor import dbstore, storage as storage_module
from hathor.cli import CliContext, cli
from hathor.client import HathorClient
from hathor.database.tables import Podcast
from hathor.dbstore import DATABASE_KEY, DIGEST_KEY, DatabaseMismatch, Lease, LeaseHeld, LeaseLost, MICROTIME
from hathor.exc import HathorException
from hathor.storage import S3Storage
from tests.utils import exported

PREFIX = 'lib'
OBJECT = f'{PREFIX}/{DATABASE_KEY}'
NOTE = f'{PREFIX}/{DIGEST_KEY}'
LEASE = 'hathor-db'


class Response:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body
        self.text = str(body)

    def json(self):
        return deepcopy(self._body)


class FakeKube:
    '''
    The part of the Kubernetes API a Lease needs: it refuses an update that names a stale resourceVersion
    '''
    def __init__(self):
        self.leases = {}
        self.version = 0
        self.down = False

    def _store(self, body):
        self.version += 1
        body = deepcopy(body)
        body['metadata']['resourceVersion'] = str(self.version)
        self.leases[body['metadata']['name']] = body
        return body

    def request(self, method, url, headers=None, timeout=None, verify=None, json=None):  # pylint: disable=too-many-arguments,unused-argument
        if self.down:
            raise RequestsConnectionError('api server unreachable')
        name = url.rsplit('/', 1)[-1]
        if method == 'GET':
            return Response(200, self.leases[name]) if name in self.leases else Response(404, 'not found')
        if method == 'POST':
            if json['metadata']['name'] in self.leases:
                return Response(409, 'exists')
            return Response(201, self._store(json))
        if json['metadata'].get('resourceVersion') != self.leases[name]['metadata']['resourceVersion']:
            return Response(409, 'conflict')
        return Response(200, self._store(json))

    def holder(self):
        return self.leases[LEASE]['spec'].get('holderIdentity')

    def lapse(self):
        '''
        Make the Lease look like its holder died long ago
        '''
        self.leases[LEASE]['spec']['renewTime'] = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime(MICROTIME)

    def take_over(self, who='someone-else'):
        spec = {**self.leases[LEASE]['spec'], 'holderIdentity': who, 'renewTime': datetime.now(timezone.utc).strftime(MICROTIME)}
        self._store({**self.leases[LEASE], 'spec': spec})


@pytest.fixture(name='kube')
def kube_fixture(monkeypatch):
    fake = FakeKube()
    monkeypatch.setenv('KUBERNETES_SERVICE_HOST', '10.0.0.1')
    monkeypatch.setattr(dbstore.requests, 'Session', lambda: fake)
    monkeypatch.setattr(dbstore, 'sleep', lambda _seconds: None)
    return fake


def database_file(path, names):
    '''
    A hathor database with these podcasts in it
    '''
    with HathorClient(database_connection_string=f'sqlite:///{path}') as client:
        for name in names:
            client.db_session.add(Podcast(name=name, archive_type='rss', broadcast_id=name))
        client.db_session.commit()
    return Path(path).read_bytes()


@pytest.fixture(name='world')
def world_fixture(tmp_path, bucket, kube):
    bucket.objects[OBJECT] = database_file(tmp_path / 'seed.db', ['Alpha'])
    options = {'podcast_directory': tmp_path / 'library', 'scratch_directory': tmp_path / 'scratch',
               'object_storage': {'bucket': 'media', 'prefix': PREFIX},
               'database_in_bucket': {'lease': LEASE, 'namespace': 'hathor', 'wait_seconds': 0}}
    return options, bucket, kube


def names_in(data, tmp_path):
    copy = tmp_path / 'inspect.db'
    copy.write_bytes(data)
    with closing(connect(copy)) as connection:
        return sorted(row[0] for row in connection.execute('select name from podcast'))


def test_a_writer_edits_the_database_and_uploads_it_when_it_closes(world, tmp_path):
    options, bucket, kube = world
    client = HathorClient(**options)
    assert kube.holder() is not None
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha']
    client.close()
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha', 'Beta']
    assert kube.holder() is None


def test_closing_twice_uploads_once(world):
    options, bucket, _kube = world
    client = HathorClient(**options)
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    client.close()
    client.close()
    assert len([call for call in bucket.calls if call[0] == 'upload_file']) == 1


def test_an_unchanged_database_is_not_uploaded(world):
    options, bucket, kube = world
    HathorClient(**options).close()
    assert not [call for call in bucket.calls if call[0] == 'upload_file']
    assert kube.holder() is None


def test_a_reader_takes_no_lease_and_uploads_nothing(world, tmp_path):
    options, bucket, kube = world
    with HathorClient(**options, read_only=True) as client:
        client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
        client.db_session.commit()
    assert not kube.leases
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha']


def test_a_reader_runs_while_a_writer_holds_the_lease(world):
    options, _bucket, _kube = world
    writer = HathorClient(**options)
    with HathorClient(**options, read_only=True) as reader:
        assert reader.db_session.query(Podcast).count() == 1
    writer.close()


def test_a_second_writer_is_refused_while_the_first_holds_the_lease(world):
    options, bucket, kube = world
    writer = HathorClient(**options)
    downloads = len([call for call in bucket.calls if call[0] == 'get_file'])
    with pytest.raises(LeaseHeld, match='is held by'):
        HathorClient(**options)
    assert len([call for call in bucket.calls if call[0] == 'get_file']) == downloads
    writer.close()
    HathorClient(**options).close()
    assert kube.holder() is None


def test_a_waiting_writer_gets_the_lease_when_the_holder_lets_go(world):
    options, _bucket, kube = world
    options['database_in_bucket']['wait_seconds'] = 60
    writer = HathorClient(**options)
    waits = []

    def release_on_the_second_wait(_seconds):
        waits.append(1)
        if len(waits) == 2:
            writer.close()
    dbstore.sleep = release_on_the_second_wait
    try:
        HathorClient(**options).close()
    finally:
        dbstore.sleep = lambda _seconds: None
    assert len(waits) == 2
    assert kube.holder() is None


def test_a_lease_whose_holder_died_is_taken_over(world, tmp_path):
    options, bucket, kube = world
    crashed = HathorClient(**options)
    kube.lapse()
    client = HathorClient(**options)
    assert kube.leases[LEASE]['spec']['leaseTransitions'] == 1
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    client.close()
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha', 'Beta']
    crashed.database._open = False  # pylint: disable=protected-access


def test_there_is_no_database_to_open(world):
    options, bucket, kube = world
    del bucket.objects[OBJECT]
    with pytest.raises(HathorException, match='hathor database import'):
        HathorClient(**options)
    assert kube.holder() is None


def test_a_lease_that_was_lost_means_nothing_is_uploaded(world, tmp_path):
    options, bucket, kube = world
    client = HathorClient(**options)
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    kube.take_over()
    client.database.lease.lost = True
    with pytest.raises(LeaseLost, match='nothing was uploaded'):
        client.close()
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha']
    assert kube.holder() == 'someone-else'


def test_an_object_that_changed_under_the_lease_is_not_overwritten(world, tmp_path):
    options, bucket, kube = world
    client = HathorClient(**options)
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    bucket.objects[OBJECT] = database_file(tmp_path / 'other.db', ['Gamma'])
    with pytest.raises(HathorException, match='changed while this run held the lease'):
        client.close()
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Gamma']
    assert kube.holder() is None


def test_a_database_that_did_not_migrate_is_not_uploaded(world, mocker):
    options, bucket, kube = world
    mocker.patch('hathor.client.migrate', side_effect=RuntimeError('boom'))
    with pytest.raises(RuntimeError):
        HathorClient(**options)
    assert not [call for call in bucket.calls if call[0] == 'upload_file']
    assert kube.holder() is None


def test_the_settings_are_checked(world, tmp_path):
    options, _bucket, _kube = world
    with pytest.raises(HathorException, match='needs object_storage'):
        HathorClient(podcast_directory=tmp_path, database_in_bucket={'lease': LEASE})
    with pytest.raises(HathorException, match='database_connection_string is for a database on disk'):
        HathorClient(**options, database_connection_string='sqlite:///x.db')
    with pytest.raises(HathorException, match='Unknown database_in_bucket options'):
        HathorClient(**{**options, 'database_in_bucket': {'lease': LEASE, 'size': 3}})
    with pytest.raises(HathorException, match='needs a name'):
        HathorClient(**{**options, 'database_in_bucket': {'namespace': 'hathor'}})
    with pytest.raises(HathorException, match='under 30 seconds'):
        HathorClient(**{**options, 'database_in_bucket': {'lease': LEASE, 'ttl_seconds': 10}})


def test_a_release_is_a_hint_not_a_requirement(world, kube):
    options, _bucket, _kube = world
    client = HathorClient(**options)
    kube.down = True
    client.close()
    kube.down = False
    # Nobody released it, so it holds until it lapses
    assert kube.holder() is not None
    kube.lapse()
    HathorClient(**options).close()


def lease_with_loop(kube, waits, logger=None):
    lease = Lease(LEASE, namespace='hathor', ttl_seconds=60, wait_seconds=0, session=kube, logger=logger)
    lease.acquire()
    lease._stop.set()  # pylint: disable=protected-access
    lease._thread.join()  # pylint: disable=protected-access
    lease._stop = MagicMock()  # pylint: disable=protected-access
    lease._stop.wait.side_effect = waits  # pylint: disable=protected-access
    return lease


def test_the_loop_renews_until_it_is_stopped(kube):
    lease = lease_with_loop(kube, [False, False, True])
    before = kube.leases[LEASE]['spec']['renewTime']
    lease._renew_loop()  # pylint: disable=protected-access
    assert kube.leases[LEASE]['spec']['renewTime'] >= before
    assert int(kube.leases[LEASE]['metadata']['resourceVersion']) >= 3
    assert not lease.lost


def test_the_loop_notes_a_lease_taken_by_someone_else(kube):
    logger = MagicMock()
    lease = lease_with_loop(kube, [False, True], logger=logger)
    kube.take_over()
    lease._renew_loop()  # pylint: disable=protected-access
    assert lease.lost
    logger.error.assert_called_once()
    with pytest.raises(LeaseLost):
        lease.check()


def test_the_loop_rides_out_a_short_outage_but_not_a_long_one(kube, monkeypatch):
    logger = MagicMock()
    lease = lease_with_loop(kube, [False, True], logger=logger)
    kube.down = True
    lease._renew_loop()  # pylint: disable=protected-access
    assert not lease.lost
    logger.warning.assert_called_once()
    kube.down = False
    lease.release()
    lease = lease_with_loop(kube, [False, True], logger=logger)
    kube.down = True
    monkeypatch.setattr(dbstore, 'monotonic', lambda: lease._last_renewed + 61)  # pylint: disable=protected-access
    lease._renew_loop()  # pylint: disable=protected-access
    assert lease.lost


def test_renew_says_when_the_lease_is_someone_elses_after_the_answer(kube):
    lease = Lease(LEASE, namespace='hathor', wait_seconds=0, session=kube)
    lease.acquire()
    lease._stop.set()  # pylint: disable=protected-access
    kube.leases[LEASE]['spec']['holderIdentity'] = 'someone-else'
    lease._object['spec']['holderIdentity'] = 'someone-else'  # pylint: disable=protected-access
    with pytest.raises(LeaseLost, match='someone else'):
        lease.renew()


def test_an_unexpected_answer_from_the_api_server_is_an_error(kube):
    kube.request = lambda *_args, **_kwargs: Response(403, 'forbidden')
    with pytest.raises(HathorException, match='Could not read the lease: HTTP 403'):
        Lease(LEASE, namespace='hathor', wait_seconds=0, session=kube).acquire()


def test_a_lease_created_by_another_writer_first_is_held(kube):
    original = kube.request

    def racing(method, url, **kwargs):
        if method == 'GET' and not kube.leases:
            response = original(method, url, **kwargs)
            kube._store({'metadata': {'name': LEASE}, 'spec': {'holderIdentity': 'faster'}})  # pylint: disable=protected-access
            return response
        return original(method, url, **kwargs)
    kube.request = racing
    with pytest.raises(LeaseHeld, match='just created'):
        Lease(LEASE, namespace='hathor', wait_seconds=0, session=kube).acquire()


def test_a_lease_taken_between_the_read_and_the_update_is_held(kube):
    kube._store({'metadata': {'name': LEASE}, 'spec': {'holderIdentity': None}})  # pylint: disable=protected-access
    original = kube.request

    def racing(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if method == 'GET':
            kube.take_over()
        return response
    kube.request = racing
    with pytest.raises(LeaseHeld, match='first'):
        Lease(LEASE, namespace='hathor', wait_seconds=0, session=kube).acquire()


def test_the_lease_needs_a_cluster(monkeypatch):
    monkeypatch.delenv('KUBERNETES_SERVICE_HOST', raising=False)
    with pytest.raises(HathorException, match='Not in a cluster'):
        Lease(LEASE, namespace='hathor')


def test_the_namespace_comes_from_the_pod(monkeypatch, tmp_path):
    monkeypatch.setenv('KUBERNETES_SERVICE_HOST', '10.0.0.1')
    with pytest.raises(HathorException, match='namespace given and the pod has none'):
        Lease(LEASE)
    (tmp_path / 'namespace').write_text('hathor\n', encoding='utf-8')
    monkeypatch.setattr(dbstore, 'IN_CLUSTER', tmp_path)
    assert Lease(LEASE).namespace == 'hathor'


def test_the_token_is_sent_when_there_is_one(kube, tmp_path):
    token = tmp_path / 'token'
    token.write_text('abc\n', encoding='utf-8')
    seen = []
    original = kube.request
    kube.request = lambda method, url, headers=None, **kwargs: (seen.append(headers), original(method, url, headers=headers, **kwargs))[1]
    lease = Lease(LEASE, namespace='hathor', wait_seconds=0, session=kube, token_file=token)
    lease.acquire()
    lease.release()
    assert seen[0] == {'Authorization': 'Bearer abc'}


def write_config(tmp_path, options):
    config = tmp_path / 'config.yml'
    lines = ['hathor:'] + [f'  {key}: {value!r}' if not isinstance(value, dict) else
                           f'  {key}: ' + str({k: str(v) if isinstance(v, Path) else v for k, v in value.items()})
                           for key, value in options.items()]
    config.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return config


def test_commands_that_read_take_no_lease_and_commands_that_write_do(world, tmp_path):
    options, bucket, kube = world
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})
    runner = CliRunner()
    listed = runner.invoke(cli, ['-c', str(config), 'podcast', 'list'], catch_exceptions=False)
    assert 'Alpha' in listed.output
    assert not kube.leases
    created = runner.invoke(cli, ['-c', str(config), 'podcast', 'create', 'rss', 'https://example.com/feed.xml', 'Beta'],
                            catch_exceptions=False)
    assert created.exit_code == 0
    assert kube.holder() is None and kube.leases[LEASE]['spec']['leaseTransitions'] == 0
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha', 'Beta']


def test_a_command_that_fails_still_saves_what_it_did_and_lets_go(world, tmp_path, mocker):
    options, bucket, kube = world
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})

    def create_then_fail(self, *_args, **_kwargs):
        self.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
        self.db_session.commit()
        raise HathorException('half way')
    mocker.patch.object(HathorClient, 'podcast_create', create_then_fail)
    CliRunner().invoke(cli, ['-c', str(config), 'podcast', 'create', 'rss', 'x', 'Beta'])
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha', 'Beta']
    assert kube.holder() is None


def test_import_puts_a_database_in_the_bucket_and_will_not_overwrite_one(world, tmp_path):
    options, bucket, kube = world
    del bucket.objects[OBJECT]
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})
    source = tmp_path / 'old.db'
    database_file(source, ['Old'])
    runner = CliRunner()
    imported = runner.invoke(cli, ['-c', str(config), 'database', 'import', str(source)], catch_exceptions=False)
    assert imported.exit_code == 0
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Old']
    assert kube.holder() is None
    again = runner.invoke(cli, ['-c', str(config), 'database', 'import', str(source)])
    assert again.exit_code != 0
    assert '--replace overwrites it' in str(again.exception)
    replaced = runner.invoke(cli, ['-c', str(config), 'database', 'import', '--replace', str(source)], catch_exceptions=False)
    assert replaced.exit_code == 0


def test_import_refuses_a_file_that_is_not_a_database(world, tmp_path):
    options, bucket, _kube = world
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})
    junk = tmp_path / 'junk.db'
    junk.write_bytes(b'not a database' * 100)
    result = CliRunner().invoke(cli, ['-c', str(config), 'database', 'import', '--replace', str(junk)])
    assert result.exit_code != 0
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha']


def test_export_downloads_the_database_without_a_lease(world, tmp_path):
    options, _bucket, kube = world
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})
    target = tmp_path / 'copy.db'
    result = CliRunner().invoke(cli, ['-c', str(config), 'database', 'export', str(target)], catch_exceptions=False)
    assert result.exit_code == 0
    assert names_in(target.read_bytes(), tmp_path) == ['Alpha']
    assert not kube.leases


def test_export_says_when_there_is_nothing_to_download(world, tmp_path):
    options, bucket, _kube = world
    del bucket.objects[OBJECT]
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})

    def missing(*_args, **_kwargs):
        raise dbstore.ObjectStorageException('GET returned 404')
    dbstore.get_file = missing
    result = CliRunner().invoke(cli, ['-c', str(config), 'database', 'export', str(tmp_path / 'copy.db')])
    assert result.exit_code != 0
    assert 'Could not download' in str(result.exception)


def test_the_database_commands_need_the_settings(tmp_path):
    config = tmp_path / 'config.yml'
    config.write_text('hathor: {}\n', encoding='utf-8')
    result = CliRunner().invoke(cli, ['-c', str(config), 'database', 'export', str(tmp_path / 'x.db')])
    assert 'needs object_storage and database_in_bucket' in str(result.exception)


def test_the_s3_storage_is_what_holds_it(world):
    options, _bucket, _kube = world
    client = HathorClient(**options, read_only=True)
    assert isinstance(client.storage, S3Storage)
    client.close()


def test_the_shared_context_only_makes_a_client():
    with pytest.raises(KeyError):
        assert CliContext()['something else']


def test_a_release_the_api_server_refuses_is_only_logged(kube):
    logger = MagicMock()
    lease = Lease(LEASE, namespace='hathor', wait_seconds=0, session=kube, logger=logger)
    lease.acquire()
    original = kube.request
    kube.request = lambda method, url, **kwargs: Response(500, 'broken') if method == 'PUT' else original(method, url, **kwargs)
    lease.release()
    logger.warning.assert_called_once()


def note_of(bucket):
    return loads(bucket.objects[NOTE])


def adopt(options):
    '''
    A first writer, which finds no note and records the database it found
    '''
    HathorClient(**options).close()


def test_an_upload_records_the_digest_for_the_next_writer(world):
    options, bucket, _kube = world
    client = HathorClient(**options)
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    client.close()
    note = note_of(bucket)
    assert note['sha256'] == sha256(bucket.objects[OBJECT]).hexdigest()
    assert note['size'] == len(bucket.objects[OBJECT])
    assert datetime.fromisoformat(note['written_at']).tzinfo is not None


def test_the_first_writer_after_an_upgrade_records_the_database_it_found(world):
    options, bucket, _kube = world
    assert NOTE not in bucket.objects
    adopt(options)
    assert note_of(bucket)['sha256'] == sha256(bucket.objects[OBJECT]).hexdigest()
    writes = len([call for call in bucket.calls if call[0] == 'put_bytes'])
    adopt(options)
    assert len([call for call in bucket.calls if call[0] == 'put_bytes']) == writes


def test_an_upload_the_store_dropped_is_found_by_the_next_writer(world, tmp_path, monkeypatch):
    options, bucket, kube = world
    adopt(options)
    real_upload = bucket.upload_file

    def drop_the_database(bucket_name, path, name, config=None, if_match=None):
        if name != OBJECT:
            real_upload(bucket_name, path, name, config=config, if_match=if_match)
    monkeypatch.setattr(dbstore, 'upload_file', drop_the_database)
    client = HathorClient(**options)
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    client.close()
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha']
    monkeypatch.setattr(dbstore, 'upload_file', real_upload)
    with pytest.raises(DatabaseMismatch, match='did not take effect'):
        HathorClient(**options)
    assert kube.holder() is None
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha']


def test_a_reader_is_only_warned_about_a_mismatch(world, caplog):
    options, bucket, kube = world
    adopt(options)
    bucket.objects[NOTE] = dumps({'sha256': 'ab' * 32, 'size': 1, 'written_at': 'long ago'}).encode()
    with caplog.at_level(logging.WARNING, logger='Hathor'):
        with HathorClient(**options, read_only=True) as reader:
            assert reader.db_session.query(Podcast).count() == 1
    assert 'last writer recorded uploading' in caplog.text
    assert not kube.holder()


@pytest.mark.parametrize('body', [b'not json at all', b'["a list"]', b'{"size": 3}'])
def test_a_note_that_cannot_be_read_is_replaced(world, caplog, body):
    options, bucket, _kube = world
    bucket.objects[NOTE] = body
    with caplog.at_level(logging.WARNING, logger='Hathor'):
        adopt(options)
    assert 'cannot be read' in caplog.text
    assert note_of(bucket)['sha256'] == sha256(bucket.objects[OBJECT]).hexdigest()


def test_a_note_that_cannot_be_fetched_stops_the_writer(world, monkeypatch):
    options, _bucket, kube = world

    def broken(*_args, **_kwargs):
        raise ObjectStorageException('GET returned 500')
    monkeypatch.setattr(storage_module, 'get_bytes', broken)
    with pytest.raises(HathorException, match='Could not read the digest note'):
        HathorClient(**options)
    assert kube.holder() is None


def test_a_digest_that_cannot_be_recorded_is_an_error(world, tmp_path, monkeypatch):
    options, bucket, kube = world
    adopt(options)
    before = note_of(bucket)
    client = HathorClient(**options)
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()

    def broken(*_args, **_kwargs):
        raise ObjectStorageException('PUT returned 500')
    monkeypatch.setattr(storage_module, 'put_bytes', broken)
    with pytest.raises(HathorException, match='could not be recorded'):
        client.close()
    assert names_in(bucket.objects[OBJECT], tmp_path) == ['Alpha', 'Beta']
    assert note_of(bucket) == before
    assert kube.holder() is None


def test_import_records_the_digest(world, tmp_path):
    options, bucket, _kube = world
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})
    source = tmp_path / 'old.db'
    database_file(source, ['Old'])
    result = CliRunner().invoke(cli, ['-c', str(config), 'database', 'import', '--replace', str(source)], catch_exceptions=False)
    assert result.exit_code == 0
    assert note_of(bucket)['sha256'] == sha256(source.read_bytes()).hexdigest()
    HathorClient(**options).close()


def test_accept_takes_the_database_in_the_bucket_as_the_recorded_one(world, tmp_path):
    options, bucket, kube = world
    adopt(options)
    bucket.objects[NOTE] = dumps({'sha256': 'cd' * 32, 'size': 7, 'written_at': 'long ago'}).encode()
    with pytest.raises(DatabaseMismatch):
        HathorClient(**options)
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})
    result = CliRunner().invoke(cli, ['-c', str(config), 'database', 'accept'], catch_exceptions=False)
    assert result.exit_code == 0
    assert 'Accepted the database in the bucket' in result.output
    assert note_of(bucket)['sha256'] == sha256(bucket.objects[OBJECT]).hexdigest()
    assert kube.holder() is None
    HathorClient(**options).close()


def test_accept_says_when_there_is_nothing_to_accept(world, tmp_path, monkeypatch):
    options, bucket, kube = world
    del bucket.objects[OBJECT]
    config = write_config(tmp_path, {key: str(value) if isinstance(value, Path) else value for key, value in options.items()})

    def missing(*_args, **_kwargs):
        raise ObjectStorageException('GET returned 404')
    monkeypatch.setattr(dbstore, 'get_file', missing)
    result = CliRunner().invoke(cli, ['-c', str(config), 'database', 'accept'])
    assert result.exit_code != 0
    assert 'Could not download' in str(result.exception)
    assert kube.holder() is None


def test_opening_and_closing_the_database_get_spans(world, exporters):
    options, _bucket, _kube = world
    spans, _ = exporters
    client = HathorClient(**options)
    client.db_session.add(Podcast(name='Beta', archive_type='rss', broadcast_id='beta'))
    client.db_session.commit()
    client.close()
    HathorClient(**options).close()
    done = exported(spans, 'hathor.database.', 'hathor.lease.')
    assert [(span.name, dict(span.attributes).get('uploaded'), dict(span.attributes).get('waited')) for span in done] == [
        ('hathor.lease.acquire', None, False), ('hathor.database.open', None, None), ('hathor.database.close', True, None),
        ('hathor.lease.acquire', None, False), ('hathor.database.open', None, None), ('hathor.database.close', False, None)]
    assert dict(done[1].attributes)['writer'] is True and dict(done[1].attributes)['bytes'] > 0


def test_a_reader_database_span_says_it_is_not_a_writer(world, exporters):
    options, _bucket, _kube = world
    spans, _ = exporters
    with HathorClient(**options, read_only=True):
        pass
    assert [dict(span.attributes)['writer'] for span in exported(spans, 'hathor.database.')] == [False, False]


def test_a_lease_wait_and_a_refusal_are_on_the_span(world, exporters):
    options, _bucket, _kube = world
    spans, _ = exporters
    writer = HathorClient(**options)
    with pytest.raises(LeaseHeld):
        HathorClient(**options)
    refused = exported(spans, 'hathor.lease.acquire')[-1]
    assert dict(refused.attributes)['waited'] is False
    assert refused.status.status_code.name == 'ERROR'
    options['database_in_bucket']['wait_seconds'] = 60
    dbstore.sleep = lambda _seconds: writer.close()
    try:
        HathorClient(**options).close()
    finally:
        dbstore.sleep = lambda _seconds: None
    waited = exported(spans, 'hathor.lease.acquire')[-1]
    assert dict(waited.attributes)['waited'] is True
