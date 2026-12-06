from datetime import datetime
from pathlib import Path

import pytest

from hathor.client import HathorClient
from hathor.exc import HathorException
from hathor.database.tables import PodcastEpisode
from hathor.podcast.archive import RSSManager
from hathor.storage import LocalStorage
from tests.utils import fake_download, temp_audio_file

EPISODES = [{'download_link': 'https://foo.com/example1', 'title': 'Episode 0',
             'date': datetime(2024, 12, 7, 14, 0, 0), 'description': 'Episode 0 description'}]

@pytest.fixture(name='library')
def library_fixture(tmp_path):
    root = tmp_path / 'library'
    root.mkdir()
    return root

def synced(client, mocker, audio):
    pod = client.podcast_create('rss', '1234', 'foo')
    mocker.patch.object(RSSManager, 'broadcast_update', return_value=EPISODES)
    mocker.patch.object(RSSManager, 'episode_download', side_effect=fake_download(audio))
    client.episode_sync(include_podcasts=[pod['id']])
    return pod

def test_rows_hold_keys_relative_to_the_podcast_directory(library, mocker):
    with temp_audio_file() as audio, HathorClient(podcast_directory=library) as client:
        pod = synced(client, mocker, audio)
        assert pod['file_location'] == 'foo'
        client.episode_download([1])
        assert client.episode_list()[0]['file_path'] == 'foo/2024-12-07.Episode_0.mp3'
        assert (library / 'foo' / '2024-12-07.Episode_0.mp3').is_file()

def test_a_podcast_outside_the_podcast_directory_keeps_an_absolute_path(library, tmp_path, mocker):
    elsewhere = tmp_path / 'elsewhere'
    with temp_audio_file() as audio, HathorClient(podcast_directory=library) as client:
        pod = client.podcast_create('rss', '1234', 'foo', file_location=elsewhere)
        assert pod['file_location'] == str(elsewhere.resolve())
        mocker.patch.object(RSSManager, 'broadcast_update', return_value=EPISODES)
        mocker.patch.object(RSSManager, 'episode_download', side_effect=fake_download(audio))
        client.episode_sync()
        client.episode_download([1])
        assert client.episode_list()[0]['file_path'] == str(elsewhere.resolve() / '2024-12-07.Episode_0.mp3')

def test_downloads_are_tagged_in_scratch_and_stored_afterwards(library, tmp_path, mocker):
    scratch = tmp_path / 'scratch'
    stored_after_tagging = []
    def tags(path, _tags):
        stored_after_tagging.append((Path(path).parent, Path(path).is_file()))
    mocker.patch('hathor.client.tags_update', side_effect=tags)
    with temp_audio_file() as audio, HathorClient(podcast_directory=library, scratch_directory=scratch) as client:
        synced(client, mocker, audio)
        client.episode_download([1])
        assert stored_after_tagging == [(scratch / '1', True)]
        assert client.episode_list()[0]['file_path'] == 'foo/2024-12-07.Episode_0.mp3'
        assert (library / 'foo' / '2024-12-07.Episode_0.mp3').is_file()
        assert not list((scratch / '1').iterdir())

def test_a_failed_store_leaves_no_row_pointing_at_nothing(library, mocker):
    with temp_audio_file() as audio, HathorClient(podcast_directory=library) as client:
        synced(client, mocker, audio)
        mocker.patch.object(LocalStorage, 'put_file', side_effect=OSError('disk on fire'))
        with pytest.raises(Exception, match='disk on fire'):
            client.episode_download([1])
        assert not client.episode_list()

def test_storage_with_nowhere_to_download_needs_a_scratch_directory(library, mocker):
    class RemoteLike(LocalStorage):
        def staging_path(self, directory):
            return None
    with temp_audio_file() as audio, HathorClient(podcast_directory=library, storage=RemoteLike(library)) as client:
        synced(client, mocker, audio)
        with pytest.raises(Exception, match='set scratch_directory'):
            client.episode_download([1])

def test_the_index_reads_an_absolute_key_inside_the_podcast_directory(library, tmp_path, mocker):
    # A database whose paths were not migrated (the directory was not configured yet)
    index_file = tmp_path / 'index.json'
    with temp_audio_file() as audio, HathorClient(podcast_directory=library, index_file=index_file) as client:
        synced(client, mocker, audio)
        client.episode_download([1])
        episode = client.db_session.get(PodcastEpisode, 1)
        episode.file_path = str(library / episode.file_path)
        client.db_session.commit()
        index = client.episode_index(dry_run=True)
        assert index['podcasts'][0]['episodes'][0]['path'] == 'foo/2024-12-07.Episode_0.mp3'

def test_podcast_update_file_location_to_a_relative_key(library, mocker):
    with temp_audio_file() as audio, HathorClient(podcast_directory=library) as client:
        synced(client, mocker, audio)
        client.episode_download([1])
        client.podcast_update_file_location(1, library / 'bar')
        assert client.podcast_list()[0]['file_location'] == 'bar'
        assert client.episode_list()[0]['file_path'] == 'bar/2024-12-07.Episode_0.mp3'
        assert not (library / 'foo').exists()

def test_object_storage_needs_a_scratch_directory(library, bucket):
    with pytest.raises(HathorException, match='needs scratch_directory'):
        HathorClient(podcast_directory=library, object_storage={'bucket': 'media'})
    assert not bucket.calls

@pytest.mark.usefixtures('bucket')
def test_object_storage_and_storage_are_exclusive(library, tmp_path):
    with pytest.raises(HathorException, match='not both'):
        HathorClient(podcast_directory=library, scratch_directory=tmp_path / 'scratch',
                     object_storage={'bucket': 'media'}, storage=LocalStorage(library))

def test_an_episode_is_downloaded_to_scratch_uploaded_and_deleted_from_the_bucket(library, tmp_path, bucket, mocker):
    scratch = tmp_path / 'scratch'
    with temp_audio_file() as audio, HathorClient(podcast_directory=library, scratch_directory=scratch,
                                                  object_storage={'bucket': 'media', 'prefix': 'hathor'}) as client:
        pod = synced(client, mocker, audio)
        assert pod['file_location'] == 'foo'
        client.episode_download([1])
        key = 'foo/2024-12-07.Episode_0.mp3'
        assert client.episode_list()[0]['file_path'] == key
        assert list(bucket.objects) == [f'hathor/{key}']
        assert not list(library.rglob('*.mp3'))
        assert not list(scratch.rglob('*.mp3'))
        client.episode_delete_file([1])
        assert not bucket.objects
