from datetime import datetime
from xml.etree import ElementTree as ET

import pytest
from feedparser import parse

from hathor.client import HathorClient
from hathor.exc import HathorException
from hathor.database.tables import Podcast, PodcastEpisode
from hathor.storage import S3Storage, StoredOutputs
from tests.utils import exported

BASE = 'https://example.com/hathor/token'
PREFIX = 'lib'

@pytest.fixture(name='world')
def world_fixture(tmp_path, bucket):
    library = tmp_path / 'library'
    library.mkdir()
    client = HathorClient(podcast_directory=library, scratch_directory=tmp_path / 'scratch', feed_base_url=BASE,
                          object_storage={'bucket': 'media', 'prefix': PREFIX})
    return client, bucket

def add(client, bucket, name, titles):
    podcast = Podcast(name=name, archive_type='rss', broadcast_id=name)
    client.db_session.add(podcast)
    client.db_session.commit()
    for n, title in enumerate(titles, start=1):
        key = f'{name}/ep{n}.mp3'
        bucket.objects[f'{PREFIX}/{key}'] = b'x' * (100 * n)
        client.db_session.add(PodcastEpisode(download_url=f'https://x/{name}/{n}', title=title, date=datetime(2026, 10, n),
                                             description=f'About {title}', podcast_id=podcast.id, file_path=key))
    client.db_session.commit()
    return podcast

def test_the_index_and_feeds_are_objects_under_a_dot_directory(world):
    client, bucket = world
    add(client, bucket, 'Alpha', ['A1', 'A2'])
    add(client, bucket, 'Beta', ['B1'])
    summary = client.episode_index()
    assert summary == {'index_file': 's3://media/lib/.hathor/index.json', 'podcasts': 2, 'episodes': 3, 'feeds': 2}
    assert sorted(name for name in bucket.objects if '.hathor' in name) == [
        'lib/.hathor/feeds/Alpha.xml', 'lib/.hathor/feeds/Beta.xml', 'lib/.hathor/feeds/podcasts.opml', 'lib/.hathor/index.json']
    alpha = parse(bucket.objects['lib/.hathor/feeds/Alpha.xml'])
    assert alpha.entries[0].enclosures[0].href == f'{BASE}/files/Alpha/ep2.mp3'
    assert alpha.entries[0].enclosures[0].length == '200'
    opml = ET.fromstring(bucket.objects['lib/.hathor/feeds/podcasts.opml'])
    assert [o.get('text') for o in opml.findall('body/outline')] == ['Alpha', 'Beta']

def test_the_index_checks_the_library_with_one_listing(world):
    client, bucket = world
    add(client, bucket, 'Alpha', ['A1', 'A2', 'A3'])
    bucket.calls.clear()
    client.episode_index()
    kinds = [call[0] for call in bucket.calls]
    assert kinds.count('list_objects') == 2       # the library, then the feeds to clean up
    assert 'head_object' not in kinds

def test_an_episode_missing_from_the_bucket_is_left_out(world):
    client, bucket = world
    add(client, bucket, 'Alpha', ['A1', 'A2'])
    del bucket.objects[f'{PREFIX}/Alpha/ep1.mp3']
    index = client.episode_index(dry_run=True)
    assert [e['title'] for e in index['podcasts'][0]['episodes']] == ['A2']

def test_a_feed_that_is_no_longer_wanted_is_removed_from_the_bucket(world):
    client, bucket = world
    podcast = add(client, bucket, 'Alpha', ['A1'])
    add(client, bucket, 'Beta', ['B1'])
    client.episode_index()
    client.db_session.query(PodcastEpisode).filter_by(podcast_id=podcast.id).delete()
    client.db_session.commit()
    client.episode_index()
    assert 'lib/.hathor/feeds/Alpha.xml' not in bucket.objects
    assert 'lib/.hathor/feeds/Beta.xml' in bucket.objects

def test_artwork_is_copied_next_to_the_feeds_once(world):
    client, bucket = world
    podcast = add(client, bucket, 'Alpha', ['A1'])
    bucket.objects[f'{PREFIX}/.artwork/1.jpg'] = b'jpegbytes'
    podcast.image = '.artwork/1.jpg'
    client.db_session.commit()
    client.episode_index()
    images = [name for name in bucket.objects if name.startswith('lib/.hathor/feeds/Alpha-')]
    assert len(images) == 1 and images[0].endswith('.jpg')
    assert bucket.objects[images[0]] == b'jpegbytes'
    bucket.calls.clear()
    client.episode_index()
    assert not [call for call in bucket.calls if call[0] == 'put_bytes' and call[2] == images[0]]

def test_without_a_base_url_only_the_index_is_written(tmp_path, bucket):
    library = tmp_path / 'library'
    library.mkdir()
    with HathorClient(podcast_directory=library, scratch_directory=tmp_path / 'scratch',
                      object_storage={'bucket': 'media', 'prefix': PREFIX}) as client:
        add(client, bucket, 'Alpha', ['A1'])
        assert 'feeds' not in client.episode_index()
        assert [name for name in bucket.objects if '.hathor' in name] == ['lib/.hathor/index.json']

def test_a_bucket_keeps_the_index_so_local_locations_are_refused(tmp_path, bucket):
    library = tmp_path / 'library'
    library.mkdir()
    for options in ({'index_file': tmp_path / 'index.json'}, {'feeds_directory': tmp_path / 'feeds'}):
        with pytest.raises(HathorException, match='kept in it'):
            HathorClient(podcast_directory=library, scratch_directory=tmp_path / 'scratch',
                         feed_base_url=BASE, object_storage={'bucket': 'media'}, **options)
    assert not bucket.calls

def test_stored_outputs_name_files_under_the_feeds_directory(bucket):
    outputs = StoredOutputs(S3Storage('media'))
    outputs.write_feed_file('a.xml', b'<rss/>')
    assert outputs.feed_files() == ['a.xml']
    assert outputs.has_feed_file('a.xml')
    outputs.delete_feed_file('a.xml')
    assert not bucket.objects


def test_the_index_gets_a_span(world, exporters):
    spans, _ = exporters
    client, bucket = world
    add(client, bucket, 'Alpha', ['A1', 'A2'])
    client.episode_index(dry_run=True)
    client.episode_index()
    assert [dict(span.attributes) for span in exported(spans, 'hathor.cli.episode.index')] == [
        {'dry_run': True, 'episodes': 2}, {'dry_run': False, 'episodes': 2, 'podcasts': 1}]
