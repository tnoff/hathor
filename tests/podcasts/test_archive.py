from contextlib import contextmanager
from datetime import datetime, timezone
import logging
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from time import struct_time

import pytest
from requests import ConnectionError as RequestsConnectionError, ReadTimeout
from requests.exceptions import ChunkedEncodingError
from yt_dlp.utils import DownloadError

from hathor.client import HathorClient
from hathor.exc import EpisodeNotReady, HathorException, FunctionUndefined, InsufficientSpace
from hathor.podcast.archive import ArchiveInterface, RSSManager, TwitchManager
from hathor.podcast.archive import RSS_FEED_REQUEST_TIMEOUT, RSS_FEED_RETRIES, RSS_FEED_RETRY_BACKOFF, RSS_FEED_TOTAL_TIMEOUT, curl_download, extract_twitch_video_id, fetch_feed
from hathor.podcast.archive import remove_ytdlp_intermediates
from hathor.podcast.archive import twitch_timestamp, verify_title_filters

from tests import utils as test_utils
from tests.data.rss_feed import SIMPLE_RSS_FEED

RSS_FEED_INVALID_URL = {
    'feed': {
        'link': 'https://example.foo'
    },
    'entries': [
        {
            'links': [
                {
                    'href': 'https://example.foo/download1-no-extension',
                    'type': 'audio/mpeg',
                }
            ],
            'title': 'Episode 0',
            'published_parsed': struct_time((2024, 12, 11, 22, 40, 1, 2, 346, -1)),
            'id': '123456'
        },
    ]
}

class RequestsMockObject():
    def __init__(self, headers, audio_file, status_code=200):
        self.headers = headers
        self.status_code = status_code
        self.ok = status_code < 400
        self.audio_file = audio_file

    def iter_content(self, chunk_size: None): #pylint:disable=unused-argument
        return [Path(self.audio_file).read_bytes()]


def requests_get_mock(_url, audio_file, **_):
    def func(_url, **_):
        return RequestsMockObject({
            'content-type': 'audio/mpeg',
        },
        audio_file)
    return func

def requests_get_mock_no_content(_url, audio_file, **_):
    def func(_url, **_):
        return RequestsMockObject({}, audio_file)
    return func

def test_curl_download(mocker):
    client = HathorClient()
    with TemporaryDirectory() as tmp_dir:
        parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
        parse_mock.return_value = SIMPLE_RSS_FEED
        client.podcast_create('rss', 'https://example.foo', 'temp', file_location=tmp_dir)
        client.episode_sync()
        episode_list = client.episode_list(only_files=False)
        with test_utils.temp_audio_file() as temp_audio_file:
            mocker.patch('hathor.podcast.archive.get', side_effect=requests_get_mock('https://example.foo/download1', temp_audio_file))
            client.episode_download([episode_list[0]['id']])
            episode_list = client.episode_list()
            assert 'Episode_1.mp3' in episode_list[0]['file_path']
            path = Path(episode_list[0]['file_path'])
            assert path.exists()

class ClosableRequestsMockObject(RequestsMockObject):
    closed = False

    def close(self):
        self.closed = True


def test_curl_download_defers_an_episode_that_does_not_fit(mocker, tmp_path):
    response = ClosableRequestsMockObject({'content-type': 'audio/mpeg', 'content-length': str(500 * 1024 * 1024)}, '/unused')
    mocker.patch('hathor.podcast.archive.get', return_value=response)
    mocker.patch('hathor.podcast.sizing.free_bytes', return_value=100 * 1024 * 1024)
    read = mocker.spy(ClosableRequestsMockObject, 'iter_content')
    with pytest.raises(InsufficientSpace, match='needs about 500 MiB but only 100 MiB are free'):
        curl_download('https://example.foo/big', tmp_path / 'ep')
    # The body is never read, the connection is released, and nothing is left on disk
    read.assert_not_called()
    assert response.closed
    assert not list(tmp_path.iterdir())


def test_curl_download_checks_the_size_against_the_directory_it_writes_to(mocker, tmp_path):
    response = ClosableRequestsMockObject({'content-type': 'audio/mpeg', 'content-length': '10'}, '/unused')
    mocker.patch('hathor.podcast.archive.get', return_value=response)
    free = mocker.patch('hathor.podcast.sizing.free_bytes', return_value=0)
    target = tmp_path / 'podcast' / 'ep'
    with pytest.raises(InsufficientSpace):
        curl_download('https://example.foo/big', target)
    free.assert_called_once_with(target.parent)


def test_curl_download_that_fits_downloads(mocker, tmp_path):
    with test_utils.temp_audio_file() as temp_audio_file:
        size = Path(temp_audio_file).stat().st_size
        response = ClosableRequestsMockObject({'content-type': 'audio/mpeg', 'content-length': str(size)}, temp_audio_file)
        mocker.patch('hathor.podcast.archive.get', return_value=response)
        mocker.patch('hathor.podcast.sizing.free_bytes', return_value=size)
        path, downloaded = curl_download('https://example.foo/ok', tmp_path / 'ep')
    assert downloaded == size
    assert path.stat().st_size == size
    assert not response.closed


def test_curl_download_missing_directory(mocker):
    client = HathorClient()
    with TemporaryDirectory() as tmp_dir:
        podcast_dir = Path(tmp_dir) / 'does' / 'not' / 'exist'
        parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
        parse_mock.return_value = SIMPLE_RSS_FEED
        client.podcast_create('rss', 'https://example.foo', 'temp', file_location=str(podcast_dir))
        client.episode_sync()
        episode_list = client.episode_list(only_files=False)
        with test_utils.temp_audio_file() as temp_audio_file:
            mocker.patch('hathor.podcast.archive.get', side_effect=requests_get_mock('https://example.foo/download1', temp_audio_file))
            client.episode_download([episode_list[0]['id']])
            assert Path(client.episode_list()[0]['file_path']).exists()

def test_curl_download_no_content_type(mocker):
    client = HathorClient()
    with TemporaryDirectory() as tmp_dir:
        parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
        parse_mock.return_value = SIMPLE_RSS_FEED
        client.podcast_create('rss', 'https://example.foo', 'temp', file_location=tmp_dir)
        client.episode_sync()
        episode_list = client.episode_list(only_files=False)
        with test_utils.temp_audio_file() as temp_audio_file:
            mocker.patch('hathor.podcast.archive.get', side_effect=requests_get_mock_no_content('https://example.foo/download1', temp_audio_file))
            client.episode_download([episode_list[0]['id']])
            episode_list = client.episode_list()
            assert 'Episode_1.mp3' in episode_list[0]['file_path']
            path = Path(episode_list[0]['file_path'])
            assert path.exists()

def test_curl_download_invalid_type(mocker):
    client = HathorClient()
    with TemporaryDirectory() as tmp_dir:
        parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
        parse_mock.return_value = RSS_FEED_INVALID_URL
        client.podcast_create('rss', 'https://example.foo', 'temp', file_location=tmp_dir)
        client.episode_sync()
        episode_list = client.episode_list(only_files=False)
        with test_utils.temp_audio_file() as temp_audio_file:
            mocker.patch('hathor.podcast.archive.get', side_effect=requests_get_mock_no_content('https://example.foo/download1-no-extension', temp_audio_file))
            with pytest.raises(HathorException) as error:
                client.episode_download([episode_list[0]['id']])
            assert 'Unable to determine extension type for url' in str(error.value)

def test_curl_download_http_error(mocker):
    mocker.patch('hathor.podcast.archive.get', return_value=RequestsMockObject({'content-type': 'application/json'}, None, status_code=404))
    with pytest.raises(HathorException) as error:
        curl_download('https://example.foo/gone', Path('/tmp/unused'))
    assert 'status code: 404' in str(error.value)

RSS_FEED_XML = b'''<?xml version="1.0"?>
<rss version="2.0"><channel><title>t</title><link>https://example.foo/</link>
<item><title>e</title><guid>g</guid><enclosure url="/audio/e.mp3" type="audio/mpeg" length="1"/></item>
</channel></rss>'''

class FeedResponse():
    def __init__(self, status_code=200, content=RSS_FEED_XML, error=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.content = content
        self.error = error
        self.closed = False
        self.url = 'https://cdn.example.foo/feed.xml'
        self.headers = {'content-type': 'application/rss+xml'}

    def iter_content(self, **_):
        # Two chunks, so joining them back together is exercised
        half = len(self.content) // 2
        yield self.content[:half]
        if self.error:
            raise self.error
        yield self.content[half:]

    def close(self):
        self.closed = True

def test_fetch_feed(mocker):
    get_mock = mocker.patch('hathor.podcast.archive.get', return_value=FeedResponse())
    data = fetch_feed('https://example.foo/feed.xml')
    assert data['feed']['link'] == 'https://example.foo/'
    assert data['entries'][0]['title'] == 'e'
    assert data['entries'][0]['links'][0]['rel'] == 'enclosure'
    assert get_mock.call_args.kwargs['timeout'] == RSS_FEED_REQUEST_TIMEOUT
    assert get_mock.call_args.kwargs['stream'] is True
    assert get_mock.call_args.kwargs['headers']['User-Agent'].startswith('feedparser/')

def test_fetch_feed_timeout(mocker):
    sleep_mock = mocker.patch('hathor.podcast.archive.sleep')
    get_mock = mocker.patch('hathor.podcast.archive.get', side_effect=ReadTimeout('read timed out'))
    with pytest.raises(HathorException) as error:
        fetch_feed('https://example.foo/feed.xml')
    assert 'Unable to fetch rss feed https://example.foo/feed.xml' in str(error.value)
    assert 'read timed out' in str(error.value)
    assert get_mock.call_count == RSS_FEED_RETRIES + 1
    assert sleep_mock.call_count == RSS_FEED_RETRIES
    sleep_mock.assert_called_with(RSS_FEED_RETRY_BACKOFF)

def test_fetch_feed_gets_a_client_span_with_its_attempts(mocker, exporters):
    spans, _ = exporters
    mocker.patch('hathor.podcast.archive.sleep')
    mocker.patch('hathor.podcast.archive.get', side_effect=[ReadTimeout('read timed out'), FeedResponse()])
    fetch_feed('https://example.foo/feed.xml')
    span = test_utils.finished(spans)['hathor.feed.fetch']
    assert span.kind.name == 'CLIENT'
    assert dict(span.attributes) == {'attempts': 2}

def test_fetch_feed_retry_then_success(mocker, caplog):
    sleep_mock = mocker.patch('hathor.podcast.archive.sleep')
    get_mock = mocker.patch('hathor.podcast.archive.get',
                            side_effect=[ReadTimeout('read timed out'), RequestsConnectionError('reset'), FeedResponse()])
    with caplog.at_level(logging.WARNING):
        data = fetch_feed('https://example.foo/feed.xml')
    assert data['entries'][0]['title'] == 'e'
    assert get_mock.call_count == 3
    assert sleep_mock.call_count == 2
    assert 'read timed out, retrying' in caplog.text
    assert 'attempt 2 of 2' in caplog.text

def test_fetch_feed_retry_5xx(mocker):
    mocker.patch('hathor.podcast.archive.sleep')
    bad = FeedResponse(status_code=502)
    mocker.patch('hathor.podcast.archive.get', side_effect=[bad, FeedResponse()])
    data = fetch_feed('https://example.foo/feed.xml')
    assert data['entries'][0]['title'] == 'e'
    assert bad.closed

def test_fetch_feed_http_error(mocker):
    sleep_mock = mocker.patch('hathor.podcast.archive.sleep')
    response = FeedResponse(status_code=503)
    get_mock = mocker.patch('hathor.podcast.archive.get', return_value=response)
    with pytest.raises(HathorException) as error:
        fetch_feed('https://example.foo/feed.xml')
    assert 'status code: 503' in str(error.value)
    assert response.closed
    assert get_mock.call_count == RSS_FEED_RETRIES + 1
    assert sleep_mock.call_count == RSS_FEED_RETRIES

def test_fetch_feed_no_retry_4xx(mocker):
    sleep_mock = mocker.patch('hathor.podcast.archive.sleep')
    response = FeedResponse(status_code=404)
    get_mock = mocker.patch('hathor.podcast.archive.get', return_value=response)
    with pytest.raises(HathorException) as error:
        fetch_feed('https://example.foo/feed.xml')
    assert 'status code: 404' in str(error.value)
    assert response.closed
    assert get_mock.call_count == 1
    sleep_mock.assert_not_called()

def test_fetch_feed_retry_stops_at_deadline(mocker):
    # Not enough of the total deadline left for another backoff, so fail rather than overrun it
    sleep_mock = mocker.patch('hathor.podcast.archive.sleep')
    get_mock = mocker.patch('hathor.podcast.archive.get', side_effect=ReadTimeout('read timed out'))
    mocker.patch('hathor.podcast.archive.monotonic', side_effect=[0, RSS_FEED_TOTAL_TIMEOUT - 1])
    with pytest.raises(HathorException) as error:
        fetch_feed('https://example.foo/feed.xml')
    assert 'read timed out' in str(error.value)
    assert get_mock.call_count == 1
    sleep_mock.assert_not_called()

def test_fetch_feed_total_timeout(mocker):
    # A host that keeps sending bytes never trips the per read timeout, only the overall deadline
    response = FeedResponse()
    mocker.patch('hathor.podcast.archive.get', return_value=response)
    mocker.patch('hathor.podcast.archive.monotonic', side_effect=[0, RSS_FEED_TOTAL_TIMEOUT + 1])
    with pytest.raises(HathorException) as error:
        fetch_feed('https://example.foo/feed.xml')
    assert f'not finished after {RSS_FEED_TOTAL_TIMEOUT} seconds' in str(error.value)
    assert response.closed

def test_fetch_feed_dropped_midway(mocker):
    mocker.patch('hathor.podcast.archive.sleep')
    response = FeedResponse(error=ChunkedEncodingError('connection broken'))
    mocker.patch('hathor.podcast.archive.get', return_value=response)
    with pytest.raises(HathorException) as error:
        fetch_feed('https://example.foo/feed.xml')
    assert 'connection broken' in str(error.value)
    assert response.closed

def test_title_filters():
    no_filters = verify_title_filters([], 'foo')
    assert no_filters is True
    good_filter = verify_title_filters([r'^foo$'], 'foo')
    assert good_filter is True
    bad_filter = verify_title_filters([r'^foo$'], 'bar')
    assert bad_filter is False

def test_archive_interface():
    manager = ArchiveInterface(logging)
    with pytest.raises(FunctionUndefined) as error:
        manager.broadcast_update('foo')
    assert 'No broadcast update for class' in str(error.value)
    with pytest.raises(FunctionUndefined) as error:
        manager.episode_download('foo', 'bar')
    assert 'No episode download for class' in str(error.value)

def test_rss_interface_broadcast_update(mocker):
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = SIMPLE_RSS_FEED
    episode_list = manager.broadcast_update('https://example.foo')
    assert episode_list[0]['title'] == 'Episode 0'

def test_rss_interface_broadcast_update_max_results(mocker):
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = SIMPLE_RSS_FEED
    episode_list = manager.broadcast_update('https://example.foo', max_results=1)
    assert episode_list[0]['title'] == 'Episode 0'
    assert len(episode_list) == 1

def test_rss_interface_broadcast_update_filters(mocker):
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = SIMPLE_RSS_FEED
    episode_list = manager.broadcast_update('https://example.foo', filters=[r'^Episode 1'])
    assert episode_list[0]['title'] == 'Episode 1'
    assert len(episode_list) == 1

def test_rss_valid_id(mocker):
    rss_feed_with_id = {
        'feed': {
            'link': 'https://example.foo'
        },
        'entries': [
            {
                'title': 'Episode 0',
                'published_parsed': struct_time((2024, 12, 11, 22, 40, 1, 2, 346, -1)),
                'id': 'https://example.foo/download1.mp3'
            },
        ]
    }
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = rss_feed_with_id
    episode_list = manager.broadcast_update('https://example.foo')
    assert episode_list[0]['title'] == 'Episode 0'
    assert len(episode_list) == 1

def test_rss_prefers_enclosure_over_id(mocker):
    rss_feed = {
        'feed': {'link': 'https://example.foo'},
        'entries': [
            {
                'title': 'Episode 0',
                'published_parsed': struct_time((2024, 12, 11, 22, 40, 1, 2, 346, -1)),
                'id': 'https://api.example.foo/episode/1',
                'links': [
                    {'rel': 'alternate', 'type': 'text/html', 'href': 'https://example.foo/page'},
                    {'rel': 'enclosure', 'type': 'audio/mpeg', 'href': 'https://cdn.example.foo/1.mp3'},
                ],
            },
        ]
    }
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = rss_feed
    episode_list = manager.broadcast_update('https://example.foo')
    assert episode_list[0]['download_link'] == 'https://cdn.example.foo/1.mp3'

def test_rss_skips_html_links(mocker):
    rss_feed = {
        'feed': {'link': 'https://example.foo'},
        'entries': [
            {
                'title': 'Episode 0',
                'published_parsed': struct_time((2024, 12, 11, 22, 40, 1, 2, 346, -1)),
                'id': 'not-a-url',
                'links': [
                    {'rel': 'alternate', 'type': 'text/html', 'href': 'https://example.foo/page'},
                    {'rel': 'related', 'type': 'audio/mpeg', 'href': 'https://example.foo/1.mp3'},
                ],
            },
        ]
    }
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = rss_feed
    episode_list = manager.broadcast_update('https://example.foo')
    assert episode_list[0]['download_link'] == 'https://example.foo/1.mp3'

def test_rss_invalid_feed(mocker):
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = {
        'entries': [
            {
                'link': 'https://example.foo/download1',
                'title': 'Episode 0',
                'published_parsed': struct_time((2024, 12, 11, 22, 40, 1, 2, 346, -1)),
            },
            {
                'link': 'https://example.foo/download2',
                'title': 'Episode 1',
                'published_parsed': struct_time((2024, 12, 11, 23, 40, 1, 2, 346, -1)),
            },
        ]
    }
    with pytest.raises(HathorException) as error:
        manager.broadcast_update('https://example.foo')
    assert 'Invalid data from rss feed' in str(error.value)

def test_rss_invalid_link(mocker):
    manager = RSSManager(logging)
    parse_mock = mocker.patch('hathor.podcast.archive.fetch_feed')
    parse_mock.return_value = {
        'feed': {
            'link': 'https://example.foo'
        },
        'entries': [
            {
                'title': 'Episode 0',
                'published_parsed': struct_time((2024, 12, 11, 22, 40, 1, 2, 346, -1)),
            },
            {
                'link': 'https://example.foo/download2',
                'title': 'Episode 1',
                'published_parsed': struct_time((2024, 12, 11, 23, 40, 1, 2, 346, -1)),
            },
        ]
    }
    with pytest.raises(HathorException) as error:
        manager.broadcast_update('https://example.foo')
    assert 'Cannot find valid url for episode' in str(error.value)

def test_ress_interface_episode_download(mocker):
    manager = RSSManager(logging)
    with test_utils.temp_audio_file() as temp_audio_file:
        mocker.patch('hathor.podcast.archive.get', side_effect=requests_get_mock('https://example.foo/download1', temp_audio_file))
        with TemporaryDirectory() as temp_dir:
            path, size = manager.episode_download('https://example.foo/download1', f'{temp_dir}/episode0')
            assert size == Path(path).stat().st_size
            assert 'episode0.mp3' in str(path)

# Keep test function names off exactly 40 characters. Trufflehog's Lob detector
# matches `test_` followed by 35 word characters, so a 40 character test name is
# picked up as a verified Lob key and fails the pr-check:secrets scan.
TWITCH_PUBLISHED_AT = '2026-08-11T17:55:36Z'


class TwitchResponseMock():
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def twitch_video(video_id=None, title='Stream 0', description='a description',
                 thumbnail='https://static.twitch.tv/thumb.jpg',
                 stream_id=None, user_id='555'):
    vid = video_id or str(random.randint(100000, 999999))
    return {
        'id': vid,
        'user_id': user_id,
        'stream_id': stream_id,
        'title': title,
        'description': description,
        'published_at': TWITCH_PUBLISHED_AT,
        'url': f'https://www.twitch.tv/videos/{vid}',
        'thumbnail_url': thumbnail,
    }


def twitch_post_mock(token='token123'):
    def func(_url, params=None, timeout=None): #pylint:disable=unused-argument
        return TwitchResponseMock({'access_token': token, 'expires_in': 5000})
    return func


def twitch_get_mock(routes, calls=None):
    def func(url, params=None, headers=None, timeout=None): #pylint:disable=unused-argument
        endpoint = url.rsplit('/', 1)[-1]
        if calls is not None:
            calls.append((endpoint, dict(params or {}), dict(headers or {})))
        payload = routes[endpoint]
        if callable(payload):
            payload = payload(params or {})
        return TwitchResponseMock(payload)
    return func


def build_twitch_manager(mocker, routes, calls=None, post_mock=None, **kwargs):
    mocker.patch('hathor.podcast.archive.post', side_effect=post_mock or twitch_post_mock())
    mocker.patch('hathor.podcast.archive.get', side_effect=twitch_get_mock(routes, calls))
    return TwitchManager(logging, twitch_client_id='id123',
                         twitch_client_secret='secret123', **kwargs)


def users_route(user_id='555'):
    return {'data': [{'id': user_id, 'login': 'somechannel'}]}


def test_twitch_manager_requires_client_secret():
    with pytest.raises(HathorException) as error:
        TwitchManager(logging, twitch_client_id='id123')
    assert 'Twitch client id and client secret not passed' in str(error.value)


def test_twitch_manager_requires_client_id():
    with pytest.raises(HathorException) as error:
        TwitchManager(logging, twitch_client_secret='secret123')
    assert 'Twitch client id and client secret not passed' in str(error.value)


def test_twitch_manager_ytdlp_options_default_empty(mocker):
    manager = build_twitch_manager(mocker, {})
    assert manager.ytdlp_options == {}


def test_twitch_timestamp_parses_rfc3339():
    parsed = twitch_timestamp(TWITCH_PUBLISHED_AT)
    assert parsed == datetime(2026, 8, 11, 17, 55, 36, tzinfo=timezone.utc)


@pytest.mark.parametrize('url_template,should_match', [
    ('https://www.twitch.tv/videos/{vid}', True),
    ('https://twitch.tv/videos/{vid}', True),
    ('https://www.twitch.tv/videos/{vid}?t=1h2m3s', True),
    ('https://www.twitch.tv/somechannel', False),
    ('https://example.com/videos/{vid}', False),
])
def test_extract_twitch_video_id_from_url_shapes(url_template, should_match):
    vid = str(random.randint(100000, 999999))
    result = extract_twitch_video_id(url_template.format(vid=vid))
    assert result == (vid if should_match else None)


@pytest.mark.parametrize('input_url', ['foo', ''])
def test_extract_twitch_video_id_unparseable_url(input_url):
    assert extract_twitch_video_id(input_url) is None


def test_twitch_broadcast_update(mocker):
    calls = []
    manager = build_twitch_manager(mocker, {
        'users': users_route(),
        'videos': {'data': [twitch_video(title='Stream 0'), twitch_video(title='Stream 1')]},
    }, calls=calls)
    episode_list = manager.broadcast_update('somechannel')
    assert len(episode_list) == 2
    assert episode_list[0]['title'] == 'Stream 0'
    assert episode_list[0]['description'] == 'a description'
    assert episode_list[0]['download_link'].startswith('https://www.twitch.tv/videos/')
    assert episode_list[0]['date'] == datetime(2026, 8, 11, 17, 55, 36, tzinfo=timezone.utc)
    # Past broadcasts only, highlights and uploads are not fetched
    videos_call = [c for c in calls if c[0] == 'videos'][0]
    assert videos_call[1]['type'] == 'archive'
    assert videos_call[1]['user_id'] == '555'
    assert videos_call[2]['Authorization'] == 'Bearer token123'
    assert videos_call[2]['Client-Id'] == 'id123'


def test_twitch_broadcast_update_honors_max_results(mocker):
    manager = build_twitch_manager(mocker, {
        'users': users_route(),
        'videos': {'data': [twitch_video(title='Stream 0'), twitch_video(title='Stream 1')]},
    })
    episode_list = manager.broadcast_update('somechannel', max_results=1)
    assert len(episode_list) == 1
    assert episode_list[0]['title'] == 'Stream 0'


def test_twitch_broadcast_update_filters(mocker):
    manager = build_twitch_manager(mocker, {
        'users': users_route(),
        'videos': {'data': [twitch_video(title='Stream 0'), twitch_video(title='Stream 1')]},
    })
    episode_list = manager.broadcast_update('somechannel', filters=[r'^Stream 1'])
    assert len(episode_list) == 1
    assert episode_list[0]['title'] == 'Stream 1'


def test_twitch_broadcast_update_paginates(mocker):
    def videos(params):
        if not params.get('after'):
            return {
                'data': [twitch_video(title='Stream 0')],
                'pagination': {'cursor': 'cursor123'},
            }
        return {'data': [twitch_video(title='Stream 1')], 'pagination': {}}

    calls = []
    manager = build_twitch_manager(mocker, {
        'users': users_route(),
        'videos': videos,
    }, calls=calls)
    episode_list = manager.broadcast_update('somechannel')
    assert len(episode_list) == 2
    assert [e['title'] for e in episode_list] == ['Stream 0', 'Stream 1']
    videos_calls = [c for c in calls if c[0] == 'videos']
    assert videos_calls[1][1]['after'] == 'cursor123'


def test_twitch_broadcast_update_empty_description(mocker):
    manager = build_twitch_manager(mocker, {
        'users': users_route(),
        'videos': {'data': [twitch_video(description='')]},
    })
    episode_list = manager.broadcast_update('somechannel')
    assert episode_list[0]['description'] is None


def test_twitch_broadcast_update_unknown_channel(mocker):
    manager = build_twitch_manager(mocker, {'users': {'data': []}})
    with pytest.raises(HathorException) as error:
        manager.broadcast_update('nosuchchannel')
    assert 'No twitch channel found for: nosuchchannel' in str(error.value)


def test_twitch_token_is_reused(mocker):
    post_calls = []
    def counting_post(_url, params=None, timeout=None): #pylint:disable=unused-argument
        post_calls.append(params)
        return TwitchResponseMock({'access_token': 'token123'})
    manager = build_twitch_manager(mocker, {
        'users': users_route(),
        'videos': {'data': [twitch_video()]},
    }, post_mock=counting_post)
    manager.broadcast_update('somechannel')
    manager.broadcast_update('somechannel')
    assert len(post_calls) == 1
    assert post_calls[0]['grant_type'] == 'client_credentials'
    assert post_calls[0]['client_secret'] == 'secret123'


class MockTwitchDLError():
    def extract_info(self, *args, **kwargs):
        raise DownloadError('issue downloading file')


@contextmanager
def mock_ytdlp_error(_options):
    yield MockTwitchDLError()


class MockTwitchDL():
    def __init__(self, temp_audio_file):
        self.temp_audio_file = temp_audio_file

    def extract_info(self, _download_url, download=True): #pylint:disable=unused-argument
        return {
            'requested_downloads': [
                {
                    'filepath': Path(self.temp_audio_file),
                },
            ],
        }

    def process_ie_result(self, info, download=True): #pylint:disable=unused-argument
        return info


def generate_mock_twitch(temp_audio_file, captured=None):
    @contextmanager
    def mock_twitch_client(options):
        if captured is not None:
            captured.update(options)
        yield MockTwitchDL(temp_audio_file)
    return mock_twitch_client


def _twitch_url(video_id='123456') -> str:
    return f'https://www.twitch.tv/videos/{video_id}'


def test_twitch_broadcast_download(mocker):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': [twitch_video(video_id='123456')]},
        'streams': {'data': []},
    })
    with test_utils.temp_audio_file(suffix='.mp4') as temp_audio_file:
        mocker.patch('hathor.podcast.archive.YoutubeDL',
                     side_effect=generate_mock_twitch(temp_audio_file))
        _file_path, size = manager.episode_download(_twitch_url(), 'bar')
        assert size == Path(temp_audio_file).stat().st_size


def test_twitch_download_defers_a_broadcast_that_does_not_fit(mocker, tmp_path):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': [twitch_video(video_id='123456')]},
        'streams': {'data': []},
    })
    yt = test_utils.FakeYoutubeDL({'requested_formats': [{'filesize': 600}, {'filesize': 400}]}, tmp_path / 'ep.mp4')
    mocker.patch('hathor.podcast.archive.YoutubeDL', side_effect=yt.opened)
    mocker.patch('hathor.podcast.sizing.free_bytes', return_value=1999)
    with pytest.raises(InsufficientSpace):
        manager.episode_download(_twitch_url(), str(tmp_path / 'ep'))
    # The two streams and the merged file make 2000 bytes at the peak: resolved, never downloaded
    assert [call[0] for call in yt.calls] == ['extract_info']


def test_twitch_broadcast_download_error(mocker):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': [twitch_video(video_id='123456')]},
    })
    mocker.patch('hathor.podcast.archive.YoutubeDL', side_effect=mock_ytdlp_error)
    with pytest.raises(HathorException, match='Error downloading twitch url: .*issue downloading file'):
        manager.episode_download(_twitch_url(), 'bar')


class MockTwitchPostprocessingError():
    def extract_info(self, *args, **kwargs):
        raise DownloadError('ERROR: Postprocessing: Error opening input files')


@contextmanager
def mock_ytdlp_postprocessing_error(_options):
    yield MockTwitchPostprocessingError()


def test_twitch_download_postprocessing_error_removes_leftovers(mocker, tmp_path):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': [twitch_video(video_id='123456')]},
    })
    mocker.patch('hathor.podcast.archive.YoutubeDL', side_effect=mock_ytdlp_postprocessing_error)
    leftover = tmp_path / 'ep.f137.mp4'
    leftover.write_text('partial')
    with pytest.raises(HathorException, match='Postprocessing'):
        manager.episode_download(_twitch_url(), str(tmp_path / 'ep'))
    assert not leftover.exists()


def test_remove_ytdlp_intermediates(tmp_path):
    prefix = tmp_path / '2026-09-23.Ep_6_Recap'
    leftovers = ['f137.mp4', 'f140.m4a', 'f251-drc.webm', 'f137.mp4.part', 'f137.mp4.ytdl', 'mp4.part', 'mp4.ytdl', 'temp.mp4']
    kept = ['mp4', 'mp3', 'info.json']
    for suffix in leftovers + kept:
        (tmp_path / f'2026-09-23.Ep_6_Recap.{suffix}').write_text('x')
    # Same start, different episode, and an unrelated file: neither is touched
    other = tmp_path / '2026-09-23.Ep_6_Recap_Two.f137.mp4'
    other.write_text('x')
    unrelated = tmp_path / 'notes.txt'
    unrelated.write_text('x')
    remove_ytdlp_intermediates(prefix, logging.getLogger('test'))
    for suffix in leftovers:
        assert not (tmp_path / f'2026-09-23.Ep_6_Recap.{suffix}').exists()
    for suffix in kept:
        assert (tmp_path / f'2026-09-23.Ep_6_Recap.{suffix}').exists()
    assert other.exists()
    assert unrelated.exists()


def test_remove_ytdlp_intermediates_missing_folder(tmp_path):
    remove_ytdlp_intermediates(tmp_path / 'nope' / 'ep', logging.getLogger('test'))


def test_remove_ytdlp_intermediates_unlink_fails(mocker, tmp_path, caplog):
    leftover = tmp_path / 'ep.f137.mp4'
    leftover.write_text('x')
    mocker.patch.object(Path, 'unlink', side_effect=PermissionError('denied'))
    with caplog.at_level(logging.WARNING):
        remove_ytdlp_intermediates(tmp_path / 'ep', logging.getLogger('test'))
    assert 'Unable to remove leftover download file' in caplog.text
    assert leftover.exists()


def test_twitch_download_skips_live_broadcast(mocker):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': [twitch_video(video_id='123456', stream_id='stream999')]},
        'streams': {'data': [{'id': 'stream999'}]},
    })
    yt_mock = mocker.patch('hathor.podcast.archive.YoutubeDL')
    with pytest.raises(EpisodeNotReady) as error:
        manager.episode_download(_twitch_url(), 'bar')
    assert 'Episode not ready for download' in str(error.value)
    yt_mock.assert_not_called()


def test_twitch_download_proceeds_when_other_stream_live(mocker):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': [twitch_video(video_id='123456', stream_id='stream999')]},
        'streams': {'data': [{'id': 'a-newer-stream'}]},
    })
    with test_utils.temp_audio_file(suffix='.mp4') as temp_audio_file:
        mocker.patch('hathor.podcast.archive.YoutubeDL',
                     side_effect=generate_mock_twitch(temp_audio_file))
        _file_path, size = manager.episode_download(_twitch_url(), 'bar')
        assert size == Path(temp_audio_file).stat().st_size


def test_twitch_download_skips_vod_still_processing(mocker):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': [twitch_video(
            video_id='123456',
            thumbnail='https://vod-secure.twitch.tv/_404/404_processing_320x180.png')]},
    })
    yt_mock = mocker.patch('hathor.podcast.archive.YoutubeDL')
    with pytest.raises(EpisodeNotReady) as error:
        manager.episode_download(_twitch_url(), 'bar')
    assert 'Episode not ready for download' in str(error.value)
    yt_mock.assert_not_called()


def test_twitch_download_proceeds_when_video_not_found(mocker):
    manager = build_twitch_manager(mocker, {'videos': {'data': []}})
    with test_utils.temp_audio_file(suffix='.mp4') as temp_audio_file:
        mocker.patch('hathor.podcast.archive.YoutubeDL',
                     side_effect=generate_mock_twitch(temp_audio_file))
        _file_path, size = manager.episode_download(_twitch_url(), 'bar')
        assert size == Path(temp_audio_file).stat().st_size


def test_twitch_download_proceeds_for_unparseable_url(mocker):
    manager = build_twitch_manager(mocker, {})
    with test_utils.temp_audio_file(suffix='.mp4') as temp_audio_file:
        mocker.patch('hathor.podcast.archive.YoutubeDL',
                     side_effect=generate_mock_twitch(temp_audio_file))
        _file_path, size = manager.episode_download('https://example.com/not-a-vod', 'bar')
        assert size == Path(temp_audio_file).stat().st_size


def test_twitch_download_proceeds_when_liveness_check_errors(mocker):
    def boom(*_args, **_kwargs):
        raise RuntimeError('api unreachable')
    mocker.patch('hathor.podcast.archive.post', side_effect=twitch_post_mock())
    mocker.patch('hathor.podcast.archive.get', side_effect=boom)
    manager = TwitchManager(logging, twitch_client_id='id123', twitch_client_secret='secret123')
    with test_utils.temp_audio_file(suffix='.mp4') as temp_audio_file:
        mocker.patch('hathor.podcast.archive.YoutubeDL',
                     side_effect=generate_mock_twitch(temp_audio_file))
        _file_path, size = manager.episode_download(_twitch_url(), 'bar')
        assert size == Path(temp_audio_file).stat().st_size


def test_twitch_download_ytdlp_options_override_format(mocker):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': []},
    }, ytdlp_options={'format': 'worst', 'proxy': 'socks5://localhost:1080'})
    captured = {}
    with test_utils.temp_audio_file(suffix='.mp4') as temp_audio_file:
        mocker.patch('hathor.podcast.archive.YoutubeDL',
                     side_effect=generate_mock_twitch(temp_audio_file, captured))
        manager.episode_download(_twitch_url(), 'bar')
    assert captured['format'] == 'worst'
    assert captured['proxy'] == 'socks5://localhost:1080'


def test_twitch_download_ytdlp_options_cannot_override_output(mocker):
    manager = build_twitch_manager(mocker, {
        'videos': {'data': []},
    }, ytdlp_options={'outtmpl': 'nope', 'logger': None})
    captured = {}
    with test_utils.temp_audio_file(suffix='.mp4') as temp_audio_file:
        mocker.patch('hathor.podcast.archive.YoutubeDL',
                     side_effect=generate_mock_twitch(temp_audio_file, captured))
        manager.episode_download(_twitch_url(), 'bar')
    assert captured['outtmpl'] == 'bar.%(ext)s'
    assert captured['logger'] is logging
