import pytest
import requests

from hathor.podcast import youtube_api
from hathor.podcast.youtube_api import YOUTUBE_API_URL, YOUTUBE_NUM_RETRIES, YOUTUBE_REQUEST_TIMEOUT
from hathor.podcast.youtube_api import YoutubeApi, YoutubeApiError

KEY = 'secret-api-key'
PLAYLIST_ITEMS = f'{YOUTUBE_API_URL}/playlistItems'


def error_body(message, *reasons):
    return {'error': {'code': 403, 'message': message, 'errors': [{'reason': reason} for reason in reasons]}}


@pytest.fixture(name='sleeps')
def sleeps_fixture(mocker):
    return mocker.patch('hathor.podcast.youtube_api.sleep')


def test_get_sends_the_key_in_a_header_not_the_url(requests_mock):
    requests_mock.get(PLAYLIST_ITEMS, json={'items': [1]})
    assert YoutubeApi(KEY).get('playlistItems', part='snippet', playlistId='UUabc') == {'items': [1]}
    request = requests_mock.request_history[0]
    assert request.headers['x-goog-api-key'] == KEY
    assert KEY not in request.url
    assert request.qs == {'part': ['snippet'], 'playlistid': ['uuabc']}
    assert request.timeout == YOUTUBE_REQUEST_TIMEOUT


def test_get_leaves_out_params_that_are_none(requests_mock):
    requests_mock.get(PLAYLIST_ITEMS, json={})
    YoutubeApi(KEY).get('playlistItems', part='snippet', pageToken=None)
    assert requests_mock.request_history[0].qs == {'part': ['snippet']}


def test_pages_follow_the_token_and_stop_without_one(requests_mock):
    requests_mock.get(PLAYLIST_ITEMS, [{'json': {'items': [1], 'nextPageToken': 'T2'}},
                                       {'json': {'items': [2], 'nextPageToken': 'T3'}},
                                       {'json': {'items': [3]}}])
    pages = list(YoutubeApi(KEY).pages('playlistItems', part='snippet'))
    assert [page['items'] for page in pages] == [[1], [2], [3]]
    assert [request.qs.get('pagetoken') for request in requests_mock.request_history] == [None, ['t2'], ['t3']]


def test_pages_ask_for_the_next_page_only_when_it_is_wanted(requests_mock):
    requests_mock.get(PLAYLIST_ITEMS, json={'items': [1], 'nextPageToken': 'T2'})
    pages = YoutubeApi(KEY).pages('playlistItems', part='snippet')
    next(pages)
    assert requests_mock.call_count == 1


@pytest.mark.parametrize('status', [429, 500, 503])
def test_get_retries_what_is_transient(requests_mock, sleeps, status):
    requests_mock.get(PLAYLIST_ITEMS, [{'status_code': status}, {'json': {'items': []}}])
    assert YoutubeApi(KEY).get('playlistItems') == {'items': []}
    assert requests_mock.call_count == 2
    sleeps.assert_called_once_with(youtube_api.YOUTUBE_RETRY_BACKOFF)


@pytest.mark.parametrize('reason', ['rateLimitExceeded', 'userRateLimitExceeded'])
def test_get_retries_the_rate_limit_403s(requests_mock, sleeps, reason):
    requests_mock.get(PLAYLIST_ITEMS, [{'status_code': 403, 'json': error_body('slow down', reason)},
                                       {'json': {'items': []}}])
    assert YoutubeApi(KEY).get('playlistItems') == {'items': []}
    assert sleeps.call_count == 1


def test_get_retries_a_request_that_got_no_answer(requests_mock, sleeps):
    requests_mock.get(PLAYLIST_ITEMS, [{'exc': requests.ConnectTimeout}, {'json': {'items': []}}])
    assert YoutubeApi(KEY).get('playlistItems') == {'items': []}
    assert sleeps.call_count == 1


def test_get_backs_off_exponentially_and_then_gives_up(requests_mock, sleeps):
    requests_mock.get(PLAYLIST_ITEMS, status_code=503, json=error_body('down'))
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert error.value.status == 503
    assert 'returned 503: down' in str(error.value)
    assert requests_mock.call_count == YOUTUBE_NUM_RETRIES + 1
    assert [call.args[0] for call in sleeps.call_args_list] == [
        youtube_api.YOUTUBE_RETRY_BACKOFF * 2 ** attempt for attempt in range(YOUTUBE_NUM_RETRIES)]


def test_get_honours_the_retry_count(requests_mock, sleeps):
    requests_mock.get(PLAYLIST_ITEMS, status_code=503)
    with pytest.raises(YoutubeApiError):
        YoutubeApi(KEY, num_retries=0).get('playlistItems')
    assert requests_mock.call_count == 1
    sleeps.assert_not_called()


def test_get_does_not_retry_a_spent_quota(requests_mock, sleeps):
    requests_mock.get(PLAYLIST_ITEMS, status_code=403, json=error_body('over', 'quotaExceeded'))
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert error.value.quota_exhausted
    assert error.value.reasons == ('quotaExceeded',)
    assert requests_mock.call_count == 1
    sleeps.assert_not_called()


def test_get_does_not_retry_a_missing_resource(requests_mock, sleeps):
    requests_mock.get(PLAYLIST_ITEMS, status_code=404, json=error_body('gone', 'playlistNotFound'))
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert not error.value.quota_exhausted
    assert not error.value.retryable
    assert requests_mock.call_count == 1
    sleeps.assert_not_called()


@pytest.mark.parametrize('reason', ['quotaExceeded', 'dailyLimitExceeded'])
def test_quota_reasons(reason):
    assert YoutubeApiError('x', status=403, reasons=(reason,)).quota_exhausted


def test_a_rate_limit_is_not_a_spent_quota():
    error = YoutubeApiError('x', status=403, reasons=('rateLimitExceeded',))
    assert not error.quota_exhausted
    assert error.retryable


@pytest.mark.parametrize('body', ['<html>bad gateway</html>', '[1, 2]', '{"error": "flat"}', '{"error": {"errors": [{}]}}'])
def test_an_error_body_of_the_wrong_shape_falls_back_to_the_reason_phrase(requests_mock, sleeps, body):
    requests_mock.get(PLAYLIST_ITEMS, status_code=400, text=body, reason='Bad Request')
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert str(error.value) == 'youtube playlistItems returned 400: Bad Request'
    assert not error.value.reasons
    sleeps.assert_not_called()


def test_an_error_with_no_reason_phrase_still_says_something(requests_mock):
    requests_mock.get(PLAYLIST_ITEMS, status_code=400, text='', reason='')
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert str(error.value).endswith('returned 400: no detail')


def test_an_error_entry_without_a_reason_is_skipped(requests_mock):
    requests_mock.get(PLAYLIST_ITEMS, status_code=400, json={'error': {'message': 'm', 'errors': [{}, {'reason': 'badRequest'}]}})
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert error.value.reasons == ('badRequest',)


@pytest.mark.parametrize('text', ['not json', '[1, 2]'])
def test_a_200_that_is_not_a_json_object_is_an_error(requests_mock, text):
    requests_mock.get(PLAYLIST_ITEMS, text=text)
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert 'not ' in str(error.value)
    assert error.value.status == 200


def test_a_failed_request_names_the_exception_type_and_never_the_key(requests_mock, sleeps):
    requests_mock.get(PLAYLIST_ITEMS, exc=requests.ConnectionError(f'cannot reach {PLAYLIST_ITEMS}?key={KEY}'))
    with pytest.raises(YoutubeApiError) as error:
        YoutubeApi(KEY).get('playlistItems')
    assert str(error.value) == 'youtube playlistItems request failed: ConnectionError'
    assert KEY not in str(error.value)
    assert error.value.status is None
    assert sleeps.call_count == YOUTUBE_NUM_RETRIES
