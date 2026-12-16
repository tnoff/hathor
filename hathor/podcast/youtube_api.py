from time import sleep

import requests

YOUTUBE_API_URL = 'https://www.googleapis.com/youtube/v3'
# Seconds. requests has no default timeout, and a hung connection would hold a sync forever
YOUTUBE_REQUEST_TIMEOUT = 30
# Retries after the first attempt. 429, 5xx, the rate-limit flavours of 403 and a request
# that never got an answer are retried; quotaExceeded is not, it does not recover inside a run
YOUTUBE_NUM_RETRIES = 4
# Seconds before the first retry, doubled each time
YOUTUBE_RETRY_BACKOFF = 1
# 403 reasons that clear up by themselves
YOUTUBE_RATE_LIMIT_REASONS = ('rateLimitExceeded', 'userRateLimitExceeded')
# 403 reasons that mean the daily quota is spent
YOUTUBE_QUOTA_REASONS = ('quotaExceeded', 'dailyLimitExceeded')


class YoutubeApiError(Exception):
    '''
    A YouTube Data API call failed, or answered with something that is not JSON

    status  : HTTP status code, None when no answer came back
    reasons : The `reason` of each entry in the error body, such as quotaExceeded

    The api key travels in a header, never the url, so no message here can carry it
    '''
    def __init__(self, message: str, status: int | None = None, reasons: tuple = ()):
        super().__init__(message)
        self.status = status
        self.reasons = reasons

    @property
    def quota_exhausted(self) -> bool:
        '''True when the daily quota is spent. Retrying will not clear it, the quota resets on googles clock'''
        return any(reason in YOUTUBE_QUOTA_REASONS for reason in self.reasons)

    @property
    def retryable(self) -> bool:
        '''True for the answers that are worth asking again'''
        if self.status is None:
            return True
        if self.status == 429 or self.status >= 500:
            return True
        return any(reason in YOUTUBE_RATE_LIMIT_REASONS for reason in self.reasons)


def _error_body(response: requests.Response) -> tuple[str, tuple]:
    '''
    Google wraps failures as {"error": {"message": ..., "errors": [{"reason": ...}]}}.
    Returns the message and the reasons, falling back to the HTTP reason phrase
    '''
    try:
        error = response.json()['error']
        reasons = tuple(entry['reason'] for entry in error.get('errors', []) if 'reason' in entry)
        return str(error['message']), reasons
    except (ValueError, KeyError, TypeError, AttributeError):
        return response.reason or 'no detail', ()


class YoutubeApi():
    '''
    Plain REST against the YouTube Data API v3, in place of google-api-python-client. That
    package bundles discovery documents for every Google API and releases constantly, and
    hathor calls three endpoints with an api key. Changes to those endpoints are tracked by
    Renovate, see the youtube-api-revisions datasource in renovate.json
    api_key      : Google api key
    num_retries  : Retries per request, see YOUTUBE_NUM_RETRIES
    '''
    def __init__(self, api_key: str, num_retries: int = YOUTUBE_NUM_RETRIES):
        self.num_retries = num_retries
        self.session = requests.Session()
        self.session.headers['x-goog-api-key'] = api_key

    def _get_once(self, resource: str, params: dict) -> dict:
        '''One GET of a v3 resource, returns the decoded JSON body or raises YoutubeApiError'''
        try:
            response = self.session.get(f'{YOUTUBE_API_URL}/{resource}', params=params,
                                        timeout=YOUTUBE_REQUEST_TIMEOUT)
        except requests.RequestException as error:
            # The type only, an exception message can carry the url
            raise YoutubeApiError(f'youtube {resource} request failed: {type(error).__name__}') from error
        if not response.ok:
            message, reasons = _error_body(response)
            raise YoutubeApiError(f'youtube {resource} returned {response.status_code}: {message}',
                                  status=response.status_code, reasons=reasons)
        try:
            body = response.json()
        except ValueError as error:
            raise YoutubeApiError(f'youtube {resource} returned a body that is not JSON',
                                  status=response.status_code) from error
        if not isinstance(body, dict):
            raise YoutubeApiError(f'youtube {resource} returned a body that is not an object',
                                  status=response.status_code)
        return body

    def get(self, resource: str, **params) -> dict:
        '''
        GET a v3 resource such as playlistItems, retrying what is worth retrying
        resource : Resource name
        params   : Query parameters, None values are left out
        '''
        params = {key: value for key, value in params.items() if value is not None}
        attempt = 0
        while True:
            try:
                return self._get_once(resource, params)
            except YoutubeApiError as error:
                if not error.retryable or attempt >= self.num_retries:
                    raise
            sleep(YOUTUBE_RETRY_BACKOFF * 2 ** attempt)
            attempt += 1

    def pages(self, resource: str, **params):
        '''
        Yield each page of a list resource, following nextPageToken. Lazy: a page is only
        requested when the caller asks for the next one, so stopping early costs no quota
        '''
        page_token = None
        while True:
            page = self.get(resource, pageToken=page_token, **params)
            yield page
            page_token = page.get('nextPageToken')
            if not page_token:
                return
