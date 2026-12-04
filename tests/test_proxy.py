from contextlib import contextmanager
from pathlib import Path

import pytest
import requests

from hathor import artwork, utils
from hathor.client import HathorClient
from hathor.exc import HathorException
from hathor.podcast.archive import RSSManager, TwitchManager, YoutubeManager, curl_download, fetch_feed

from tests.podcasts.test_archive import RequestsMockObject, FeedResponse, build_twitch_manager, users_route
from tests.podcasts.test_archive_youtube import MockYoutubeClient, mock_shorts_head, youtube_manager
from tests.utils import FakeYoutubeDL

PROXY = 'http://hathor-vpn.hathor.svc.cluster.local:8888'
PROXIES = {'http': PROXY, 'https': PROXY}


def test_request_proxies():
    assert utils.request_proxies(PROXY) == PROXIES
    assert utils.request_proxies(None) is None
    assert utils.request_proxies('') is None


@pytest.mark.parametrize('proxy,expected', [(PROXY, PROXIES), (None, None)])
def test_feed_fetch_goes_through_the_proxy(mocker, proxy, expected):
    get = mocker.patch('hathor.podcast.archive.get', return_value=FeedResponse())
    fetch_feed('https://example.foo/feed.xml', proxy)
    assert get.call_args.kwargs['proxies'] == expected


@pytest.mark.parametrize('proxy,expected', [(PROXY, PROXIES), (None, None)])
def test_episode_media_goes_through_the_proxy(mocker, tmp_path, proxy, expected):
    response = RequestsMockObject({'content-type': 'audio/mpeg'}, tmp_path / 'source.mp3')
    (tmp_path / 'source.mp3').write_bytes(b'audio')
    get = mocker.patch('hathor.podcast.archive.get', return_value=response)
    curl_download('https://example.foo/e.mp3', tmp_path / 'ep', proxy)
    assert get.call_args.kwargs['proxies'] == expected


def test_rss_manager_hands_its_proxy_to_feed_and_media(mocker):
    manager = RSSManager(mocker.Mock(), proxy=PROXY)
    fetch = mocker.patch('hathor.podcast.archive.fetch_feed', side_effect=HathorException('stop here'))
    with pytest.raises(HathorException):
        manager.broadcast_update('https://example.foo/feed.xml')
    fetch.assert_called_once_with('https://example.foo/feed.xml', PROXY)
    download = mocker.patch('hathor.podcast.archive.curl_download', return_value=(Path('x'), 1))
    manager.episode_download('https://example.foo/e.mp3', 'prefix')
    download.assert_called_once_with('https://example.foo/e.mp3', 'prefix', PROXY)


def test_artwork_download_goes_through_the_proxy(mocker):
    get = mocker.patch('hathor.artwork.get', side_effect=requests.ConnectionError('refused'))
    with pytest.raises(HathorException, match='Unable to download image'):
        artwork.load_image('https://cdn.example.com/cover.jpg', proxy=PROXY)
    assert get.call_args.kwargs['proxies'] == PROXIES


def test_artwork_download_without_a_proxy_is_unchanged(mocker):
    get = mocker.patch('hathor.artwork.get', side_effect=requests.ConnectionError('refused'))
    with pytest.raises(HathorException):
        artwork.load_image('https://cdn.example.com/cover.jpg')
    assert get.call_args.kwargs['proxies'] is None


def test_youtube_shorts_check_goes_through_the_proxy(mocker):
    manager = youtube_manager(mocker, MockYoutubeClient(), proxy=PROXY)
    calls = mock_shorts_head(mocker)
    manager._is_short('abcdefghijk') #pylint:disable=protected-access
    assert calls[0][1]['proxies'] == PROXIES


def captured_ytdlp(mocker, captured, path):
    '''
    Replace YoutubeDL with a fake that keeps the options it was opened with
    '''
    yt = FakeYoutubeDL({'filesize': 1}, path)

    @contextmanager
    def opened(options):
        captured.update(options)
        yield yt
    mocker.patch('hathor.podcast.archive.YoutubeDL', side_effect=opened)


def download_options(mocker, tmp_path, manager):
    media = tmp_path / 'ep.mp4'
    media.write_bytes(b'x')
    captured = {}
    captured_ytdlp(mocker, captured, media)
    manager.episode_download('https://www.youtube.com/watch?v=abcdefghijk', str(tmp_path / 'ep'))
    return captured


def youtube_ready(mocker, **kwargs):
    manager = youtube_manager(mocker, **kwargs)
    mocker.patch.object(YoutubeManager, '_youtube_vod_ready', return_value=True)
    return manager


def twitch_ready(mocker, **kwargs):
    manager = build_twitch_manager(mocker, {}, **kwargs)
    mocker.patch.object(TwitchManager, '_twitch_vod_ready', return_value=True)
    return manager


@pytest.mark.parametrize('build', [youtube_ready, twitch_ready])
def test_ytdlp_goes_through_the_proxy(mocker, tmp_path, build):
    assert download_options(mocker, tmp_path, build(mocker, proxy=PROXY))['proxy'] == PROXY


@pytest.mark.parametrize('build', [youtube_ready, twitch_ready])
def test_ytdlp_gets_no_proxy_when_none_is_set(mocker, tmp_path, build):
    assert 'proxy' not in download_options(mocker, tmp_path, build(mocker))


@pytest.mark.parametrize('build', [youtube_ready, twitch_ready])
def test_a_proxy_in_ytdlp_options_still_wins(mocker, tmp_path, build):
    manager = build(mocker, proxy=PROXY, ytdlp_options={'proxy': 'socks5://elsewhere:1080'})
    assert download_options(mocker, tmp_path, manager)['proxy'] == 'socks5://elsewhere:1080'


def test_twitch_api_calls_are_not_proxied(mocker):
    # The mocks behind these calls take a fixed set of arguments, so a `proxies` argument would fail them
    manager = build_twitch_manager(mocker, {'users': users_route('555')}, proxy=PROXY)
    assert manager._user_id('somechannel') == '555' #pylint:disable=protected-access


def test_client_hands_its_proxy_to_every_manager_and_to_artwork(mocker):
    client = HathorClient(proxy=PROXY, google_api_key='key', twitch_client_id='id', twitch_client_secret='secret')
    mocker.patch('hathor.podcast.archive.build')
    mocker.patch('hathor.podcast.archive.post', side_effect=lambda *a, **k: None)
    for archive_type in ('rss', 'youtube', 'twitch'):
        assert client._archive_manager(archive_type).proxy == PROXY #pylint:disable=protected-access
    load = mocker.patch('hathor.client.artwork.load_image', side_effect=HathorException('stop here'))
    client.podcast_directory = Path('/tmp')
    with pytest.raises(HathorException):
        client._image_load(1, 'https://cdn.example.com/cover.jpg', False) #pylint:disable=protected-access
    load.assert_called_once_with('https://cdn.example.com/cover.jpg', proxy=PROXY)


def test_client_without_a_proxy_has_none():
    client = HathorClient()
    assert client.proxy is None
    assert client._archive_manager('rss').proxy is None #pylint:disable=protected-access
