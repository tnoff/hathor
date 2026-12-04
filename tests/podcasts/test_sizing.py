import logging
from pathlib import Path

import pytest

from hathor.exc import EpisodeNotReady, InsufficientSpace
from hathor.podcast import sizing
from hathor.podcast.sizing import MIB, ensure_fits, estimate_ytdlp_peak, free_bytes, ytdlp_download_checked

from tests.utils import FakeYoutubeDL

LOGGER = logging.getLogger('test_sizing')


def test_estimate_uses_exact_size_first():
    assert estimate_ytdlp_peak({'filesize': 5000, 'filesize_approx': 9999, 'tbr': 800, 'duration': 100}) == 5000


def test_estimate_uses_the_extractors_approximation():
    assert estimate_ytdlp_peak({'filesize_approx': 7000}) == 7000


def test_estimate_falls_back_to_bitrate_times_duration():
    # HLS and DASH report no size: 800 kbit/s for 100 seconds is 10 MB
    assert estimate_ytdlp_peak({'tbr': 800, 'duration': 100}) == 10_000_000


def test_estimate_of_a_merge_counts_every_stream_on_disk_twice():
    info = {
        'duration': 100,
        'requested_formats': [
            {'filesize': 6_000_000},
            {'tbr': 80, 'duration': 100},
        ],
    }
    # 6 MB video + 1 MB audio, and the merged output is as big again
    assert estimate_ytdlp_peak(info) == 14_000_000


def test_estimate_takes_a_streams_duration_from_the_video_when_it_has_none():
    info = {'duration': 10, 'requested_formats': [{'tbr': 800}]}
    assert estimate_ytdlp_peak(info) == 1_000_000


def test_estimate_of_a_single_requested_format_is_not_doubled():
    assert estimate_ytdlp_peak({'requested_formats': [{'filesize': 4000}]}) == 4000


@pytest.mark.parametrize('info', [
    {},
    {'tbr': 800},
    {'duration': 100},
    {'requested_formats': []},
    # one stream unknown: a partial sum would under-count, so there is no estimate at all
    {'requested_formats': [{'filesize': 1000}, {}]},
])
def test_estimate_is_none_when_a_size_is_unknown(info):
    assert estimate_ytdlp_peak(info) is None


def test_free_bytes_asks_the_closest_existing_ancestor(mocker, tmp_path):
    usage = mocker.patch('hathor.podcast.sizing.shutil.disk_usage')
    usage.return_value.free = 1234
    assert free_bytes(tmp_path / 'does' / 'not' / 'exist') == 1234
    usage.assert_called_once_with(tmp_path)


def test_free_bytes_of_a_real_directory(tmp_path):
    assert free_bytes(tmp_path) > 0


def test_ensure_fits_allows_what_fits(mocker, tmp_path):
    mocker.patch.object(sizing, 'free_bytes', return_value=1000)
    ensure_fits(1000, tmp_path)


def test_ensure_fits_allows_an_unknown_size(mocker, tmp_path):
    free = mocker.patch.object(sizing, 'free_bytes', return_value=0)
    ensure_fits(None, tmp_path)
    free.assert_not_called()


def test_ensure_fits_defers_what_does_not_fit(mocker, tmp_path):
    mocker.patch.object(sizing, 'free_bytes', return_value=100 * MIB)
    with pytest.raises(InsufficientSpace, match='needs about 200 MiB but only 100 MiB are free') as error:
        ensure_fits(200 * MIB, tmp_path)
    # Callers that only know "not ready" defer it too
    assert isinstance(error.value, EpisodeNotReady)


def test_ensure_fits_logs_the_check(mocker, tmp_path, caplog):
    mocker.patch.object(sizing, 'free_bytes', return_value=5000)
    with caplog.at_level(logging.DEBUG, logger='test_sizing'):
        ensure_fits(10, tmp_path, LOGGER)
    assert 'needs about 10 bytes, 5000 free' in caplog.text


def test_checked_download_resolves_then_downloads_what_it_resolved(mocker, tmp_path, caplog):
    mocker.patch.object(sizing, 'free_bytes', return_value=10 * MIB)
    media = tmp_path / 'ep.mp4'
    media.write_bytes(b'x' * 100)
    info = {'filesize': 1000}
    yt = FakeYoutubeDL(info, media)
    with caplog.at_level(logging.INFO, logger='test_sizing'):
        data = ytdlp_download_checked(yt, 'https://example.foo/v', tmp_path, LOGGER)
    assert data['requested_downloads'][0]['filepath'] == media
    assert yt.calls == [('extract_info', 'https://example.foo/v', False), ('process_ie_result', info, True)]
    assert 'Downloaded 100 bytes, estimated peak was 1000 bytes' in caplog.text


def test_checked_download_defers_before_downloading(mocker, tmp_path):
    mocker.patch.object(sizing, 'free_bytes', return_value=1000)
    yt = FakeYoutubeDL({'filesize': 5000}, tmp_path / 'ep.mp4')
    with pytest.raises(InsufficientSpace):
        ytdlp_download_checked(yt, 'https://example.foo/v', tmp_path, LOGGER)
    assert [call[0] for call in yt.calls] == ['extract_info']


def test_checked_download_goes_ahead_when_the_size_is_unknown(mocker, tmp_path, caplog):
    mocker.patch.object(sizing, 'free_bytes', return_value=0)
    media = tmp_path / 'ep.mp4'
    media.write_bytes(b'x' * 7)
    yt = FakeYoutubeDL({}, media)
    with caplog.at_level(logging.INFO, logger='test_sizing'):
        ytdlp_download_checked(yt, 'https://example.foo/v', tmp_path, LOGGER)
    assert 'Downloaded 7 bytes, estimated peak was unknown bytes' in caplog.text
    assert Path(media).exists()
