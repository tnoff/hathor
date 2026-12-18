from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from hathor.cli import cli
from hathor.client import HathorClient
from hathor.database.tables import Podcast, PodcastEpisode
from hathor.exc import HathorException
from tests.utils import finished

PREFIX = 'lib'
LONG_AGO = datetime.now(timezone.utc) - timedelta(days=3)

@pytest.fixture(name='world')
def world_fixture(tmp_path, bucket):
    library = tmp_path / 'library'
    library.mkdir()
    client = HathorClient(podcast_directory=library, scratch_directory=tmp_path / 'scratch',
                          object_storage={'bucket': 'media', 'prefix': PREFIX})
    podcast = Podcast(name='Alpha', archive_type='rss', broadcast_id='a', image='.artwork/1.jpg')
    client.db_session.add(podcast)
    client.db_session.commit()
    client.db_session.add(PodcastEpisode(download_url='u1', title='E1', date=datetime(2026, 1, 1), description='d',
                                         podcast_id=podcast.id, file_path='Alpha/ep1.mp3'))
    client.db_session.add(PodcastEpisode(download_url='u2', title='E2', date=datetime(2026, 1, 2), description='d',
                                         podcast_id=podcast.id))
    client.db_session.commit()
    put(bucket, 'Alpha/ep1.mp3', b'12345')
    put(bucket, '.artwork/1.jpg', b'img')
    put(bucket, '.hathor/index.json', b'{}')
    return client, bucket

def put(bucket, key, data, modified=LONG_AGO):
    bucket.objects[f'{PREFIX}/{key}'] = data
    bucket.modified[f'{PREFIX}/{key}'] = modified

def test_nothing_is_an_orphan_when_every_file_has_a_row(world):
    client, _ = world
    assert client.storage_orphans() == {'orphans': [], 'too_new': 0, 'deleted': 0}

def test_a_file_without_a_row_is_found_and_left_alone_without_delete(world):
    client, bucket = world
    put(bucket, 'Alpha/crashed.mp3', b'123')
    put(bucket, '.artwork/old.jpg', b'x')
    result = client.storage_orphans()
    assert [(o['key'], o['size']) for o in result['orphans']] == [('.artwork/old.jpg', 1), ('Alpha/crashed.mp3', 3)]
    assert result['orphans'][0]['modified'] == LONG_AGO.isoformat()
    assert result['deleted'] == 0
    assert 'lib/Alpha/crashed.mp3' in bucket.objects

def test_delete_removes_the_orphans_and_nothing_else(world):
    client, bucket = world
    put(bucket, 'Alpha/crashed.mp3', b'123')
    assert client.storage_orphans(delete=True)['deleted'] == 1
    assert sorted(bucket.objects) == ['lib/.artwork/1.jpg', 'lib/.hathor/index.json', 'lib/Alpha/ep1.mp3']

def test_a_recent_file_may_be_an_upload_waiting_for_its_row(world):
    client, bucket = world
    put(bucket, 'Alpha/uploading.mp3', b'123', modified=datetime.now(timezone.utc) - timedelta(minutes=5))
    result = client.storage_orphans(delete=True)
    assert result == {'orphans': [], 'too_new': 1, 'deleted': 0}
    assert 'lib/Alpha/uploading.mp3' in bucket.objects
    assert client.storage_orphans(min_age_hours=0.01)['orphans'][0]['key'] == 'Alpha/uploading.mp3'

def test_the_sweep_refuses_to_delete_everything_for_an_empty_database(tmp_path, bucket):
    put(bucket, 'Alpha/ep1.mp3', b'12345')
    with HathorClient(podcast_directory=tmp_path, scratch_directory=tmp_path / 'scratch',
                      object_storage={'bucket': 'media', 'prefix': PREFIX}) as client:
        assert len(client.storage_orphans()['orphans']) == 1
        with pytest.raises(HathorException, match='refers to no file'):
            client.storage_orphans(delete=True)
    assert 'lib/Alpha/ep1.mp3' in bucket.objects

def test_the_sweep_is_for_a_bucket_only(tmp_path):
    with HathorClient(podcast_directory=tmp_path) as client:
        with pytest.raises(HathorException, match='only looked for in a bucket'):
            client.storage_orphans()

def test_the_command_lists_and_deletes(world, tmp_path, mocker):
    client, bucket = world
    put(bucket, 'Alpha/crashed.mp3', b'123')
    mocker.patch('hathor.cli.HathorClient', return_value=client)
    # The command closes its client, and this one has to serve a second command
    mocker.patch.object(client, 'close')
    config = tmp_path / 'config.yml'
    config.write_text('hathor: {}\n', encoding='utf-8')
    runner = CliRunner()
    listed = runner.invoke(cli, ['-c', str(config), '--json', 'orphans'], catch_exceptions=False)
    assert 'crashed.mp3' in listed.output
    assert 'lib/Alpha/crashed.mp3' in bucket.objects
    runner.invoke(cli, ['-c', str(config), 'orphans', '--delete', '--min-age-hours', '1'], catch_exceptions=False)
    assert 'lib/Alpha/crashed.mp3' not in bucket.objects


def test_the_orphan_search_gets_a_span(world, exporters):
    spans, _ = exporters
    client, bucket = world
    put(bucket, 'Alpha/crashed.mp3', b'123')
    client.storage_orphans(delete=True)
    span = finished(spans)['hathor.cli.storage.orphans']
    assert dict(span.attributes) == {'delete': True, 'min_age_hours': 24, 'orphans': 1, 'too_new': 0, 'deleted': 1}
