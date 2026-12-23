from datetime import datetime, timezone
from http.client import HTTPConnection
import logging
import signal
import socket
import struct
import threading
import time

from opentelemetry import trace
from opentelemetry.logs import get_logger_provider
from opentelemetry.trace import SpanKind, StatusCode
from s3_client import ObjectStorageException, S3RequestError
import pytest
from click.testing import CliRunner

from hathor import server
from tests.utils import FakeBucket

MODIFIED = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
MODIFIED_HEADER = 'Tue, 22 Dec 2026 12:00:00 GMT'
TOKEN = 'tok3n'
BASE = f'/hathor/{TOKEN}'
EPISODE = bytes(range(256)) * 40            # 10240 bytes, so several reads at a chunk of 4096

class Library:
    '''A running server over a FakeBucket, and a way to ask it things'''
    def __init__(self, fake, site, max_connections=64):
        self.fake = fake
        self.http = server.build_server(site, '127.0.0.1', 0, max_connections)
        self.thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def ask(self, method, path, headers=None):
        connection = HTTPConnection('127.0.0.1', self.http.server_port, timeout=5)
        try:
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            try:
                body = response.read()
            except Exception: #pylint:disable=broad-exception-caught
                body = None             # a connection dropped part way, which is what an aborted read is
            return response, body
        finally:
            connection.close()

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()

def request_spans(spans, count):
    '''
    The finished request spans, once there are `count`: the server ends a span just after the client has the answer
    '''
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        trace.get_tracer_provider().force_flush()
        found = [span for span in spans.get_finished_spans() if span.name == 'hathor.server.request']
        if len(found) >= count:
            return found
        time.sleep(0.01)
    raise AssertionError(f'Only {len(found)} of {count} request spans ended')

@pytest.fixture(autouse=True, name='keep_logger')
def keep_logger_fixture():
    '''main() and the log test put handlers on the hathor logger; later tests must find it as it was'''
    logger = logging.getLogger('hathor')
    handlers, level = list(logger.handlers), logger.level
    yield
    logger.handlers = handlers
    logger.setLevel(level)

@pytest.fixture(name='library')
def library_fixture(bucket, monkeypatch):
    monkeypatch.setattr(server, 'head_object', bucket.head_object)
    monkeypatch.setattr(server, 'get_bytes', bucket.get_bytes)
    bucket.objects['show/one.mp3'] = EPISODE
    bucket.objects['.hathor/index.json'] = b'{"podcasts": []}'
    bucket.objects['.hathor/feeds/podcasts.opml'] = b'<opml/>'
    bucket.objects['empty.bin'] = b''
    bucket.objects['sp ace/ü.m4a'] = b'audio'
    for name in bucket.objects:
        bucket.modified[name] = MODIFIED
    original = bucket.head_object
    def head_with_time(bucket_name, name, config=None):
        info = original(bucket_name, name, config)
        return None if info is None else type(info)(size=info.size, etag=info.etag, last_modified=MODIFIED, content_type=None)
    monkeypatch.setattr(server, 'head_object', head_with_time)
    found = Library(bucket, server.Site(bucket='hathor_library', token=TOKEN, config='config', chunk_bytes=4096))
    yield found
    found.close()

def test_a_file_is_served_whole_in_reads_of_one_chunk(library):
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3')
    assert response.status == 200 and body == EPISODE
    assert response.getheader('Content-Length') == str(len(EPISODE))
    assert response.getheader('Content-Type') == 'audio/mpeg'
    assert response.getheader('Accept-Ranges') == 'bytes'
    assert response.getheader('Last-Modified') == MODIFIED_HEADER
    assert response.getheader('ETag') is None
    reads = [call for call in library.fake.calls if call[0] == 'get_bytes']
    assert len(reads) == 3                     # 4096 + 4096 + 2048
    assert all(call[1] == 'hathor_library' and call[3] == 'config' for call in library.fake.calls)

@pytest.mark.parametrize('header,first,last', [
    ('bytes=0-99', 0, 99),
    ('bytes=5000-', 5000, 10239),
    ('bytes=10000-99999', 10000, 10239),      # past the end is trimmed
    ('bytes=-100', 10140, 10239),
    ('bytes=-99999', 0, 10239),               # a suffix longer than the object is all of it
    ('bytes=4090-4100', 4090, 4100),          # across a chunk boundary
])
def test_a_range_is_a_206_with_those_bytes(library, header, first, last):
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3', {'Range': header})
    assert response.status == 206 and body == EPISODE[first:last + 1]
    assert response.getheader('Content-Range') == f'bytes {first}-{last}/{len(EPISODE)}'
    assert response.getheader('Content-Length') == str(last - first + 1)

@pytest.mark.parametrize('header', ['bytes=10240-', 'bytes=20000-30000', 'bytes=-0'])
def test_a_range_past_the_end_is_a_416(library, header):
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3', {'Range': header})
    assert response.status == 416 and body == b''
    assert response.getheader('Content-Range') == f'bytes */{len(EPISODE)}'

@pytest.mark.parametrize('header', ['bytes=0-1,5-6', 'items=0-1', 'bytes=5-2', 'bytes=a-b', 'bytes=-', 'bytes=1-x', 'garbage'])
def test_a_range_it_does_not_support_is_ignored(library, header):
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3', {'Range': header})
    assert response.status == 200 and body == EPISODE

def test_if_range_with_the_last_modified_keeps_the_range(library):
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3', {'Range': 'bytes=0-9', 'If-Range': MODIFIED_HEADER})
    assert response.status == 206 and body == EPISODE[:10]

def test_if_range_with_anything_else_sends_it_all(library):
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3', {'Range': 'bytes=0-9', 'If-Range': '"some-etag"'})
    assert response.status == 200 and body == EPISODE

def test_head_has_the_headers_and_reads_no_bytes(library):
    response, body = library.ask('HEAD', f'{BASE}/files/show/one.mp3')
    assert response.status == 200 and body == b''
    assert response.getheader('Content-Length') == str(len(EPISODE))
    assert not [call for call in library.fake.calls if call[0] == 'get_bytes']

def test_head_of_a_range_says_what_the_get_would(library):
    response, _ = library.ask('HEAD', f'{BASE}/files/show/one.mp3', {'Range': 'bytes=0-9'})
    assert response.status == 206 and response.getheader('Content-Length') == '10'

def test_an_empty_object_is_a_200_with_no_body(library):
    response, body = library.ask('GET', f'{BASE}/files/empty.bin')
    assert response.status == 200 and body == b'' and response.getheader('Content-Length') == '0'
    response, _ = library.ask('GET', f'{BASE}/files/empty.bin', {'Range': 'bytes=0-'})
    assert response.status == 416

def test_the_index_is_served_from_the_hidden_directory_and_not_cached(library):
    response, body = library.ask('GET', f'{BASE}/index.json')
    assert (response.status, body, response.getheader('Content-Type')) == (200, b'{"podcasts": []}', 'application/json')
    assert response.getheader('Cache-Control') == 'no-store' and response.getheader('X-Robots-Tag') == 'noindex, nofollow'

@pytest.mark.parametrize('name,content_type', [
    ('podcasts.opml', 'text/x-opml'), ('show.xml', 'application/rss+xml'), ('show-ab12.JPG', 'image/jpeg'),
    ('show-ab12.png', 'image/png'), ('show-ab12.gif', 'image/gif'), ('show-ab12.webp', 'image/webp'),
    ('notes.txt', 'application/octet-stream'),
])
def test_the_feeds_have_the_types_we_set_and_are_not_cached(library, name, content_type):
    library.fake.objects[f'.hathor/feeds/{name}'] = b'x'
    response, body = library.ask('GET', f'{BASE}/feeds/{name}')
    assert response.status == 200 and body == b'x' and response.getheader('Content-Type') == content_type
    assert response.getheader('Cache-Control') == 'no-store' and response.getheader('X-Robots-Tag') == 'noindex, nofollow'

def test_files_are_not_marked_uncacheable_but_are_not_indexed(library):
    response, _ = library.ask('GET', f'{BASE}/files/show/one.mp3')
    assert response.getheader('Cache-Control') is None and response.getheader('X-Robots-Tag') == 'noindex, nofollow'

def test_the_page_is_served_at_the_token(library):
    response, body = library.ask('GET', f'{BASE}/')
    assert response.status == 200 and body == server.page() and b'index.json' in body
    assert response.getheader('Content-Type') == 'text/html; charset=utf-8'
    assert response.getheader('Cache-Control') == 'no-store' and response.getheader('X-Robots-Tag') == 'noindex, nofollow'
    response, body = library.ask('HEAD', f'{BASE}/')
    assert response.status == 200 and body == b'' and response.getheader('Content-Length') == str(len(server.page()))
    assert not [call for call in library.fake.calls if call[0] != 'head_object' and call[0] != 'get_bytes']

def test_health_needs_no_token_and_never_touches_the_bucket(library):
    response, body = library.ask('GET', '/_health')
    assert (response.status, body, response.getheader('Content-Type')) == (200, b'ok\n', 'text/plain')
    assert library.ask('HEAD', '/_health')[0].status == 200
    assert not library.fake.calls

def test_a_key_is_percent_decoded_and_the_query_is_ignored(library):
    response, body = library.ask('GET', f'{BASE}/files/sp%20ace/%C3%BC.m4a?x=1')
    assert response.status == 200 and body == b'audio' and response.getheader('Content-Type') == 'audio/mp4'

@pytest.mark.parametrize('path', [
    '/', '/index.json', '/hathor', '/hathor/', f'/hathor/{TOKEN}', f'{BASE}x/', '/hathor/wrong/', '/hathor/wrong/index.json',
    f'/other/{TOKEN}/', f'/hathor/{TOKEN.upper()}/', '/hathor//tok3n/', '/files/show/one.mp3', '/show/one.mp3',
    f'{BASE}/nope', f'{BASE}/files', f'{BASE}/feeds', f'{BASE}/index.json/', f'{BASE}/files/', f'{BASE}/files/show/',
    f'{BASE}/files/missing.mp3', f'{BASE}/files/show/../show/one.mp3', f'{BASE}/files/./show/one.mp3',
    f'{BASE}/files/%2e%2e/show/one.mp3', f'{BASE}/files//show/one.mp3', f'{BASE}/feeds/', f'{BASE}/feeds/missing.xml',
    f'{BASE}/feeds/..%2findex.json', f'{BASE}/feeds/a/b.xml',
    # the database and everything else in .hathor/ is not a file
    f'{BASE}/files/.hathor/hathor.db', f'{BASE}/files/.hathor/index.json', f'{BASE}/files/%2ehathor/index.json',
    f'{BASE}/files/.hathor%2Fhathor.db', f'{BASE}/files/.hathor',
])
def test_these_paths_are_a_404(library, path):
    response, body = library.ask('GET', path)
    assert response.status == 404 and body == b''
    assert not [call for call in library.fake.calls if call[0] == 'get_bytes']

def test_the_database_is_never_read_for_a_request(library):
    library.fake.objects['.hathor/hathor.db'] = b'sqlite'
    for path in (f'{BASE}/files/.hathor/hathor.db', f'{BASE}/feeds/../hathor.db'):
        assert library.ask('GET', path)[0].status == 404
    assert not library.fake.calls

@pytest.mark.parametrize('method', ['POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS'])
def test_a_verb_that_writes_is_a_405(library, method):
    response, _ = library.ask(method, f'{BASE}/files/show/one.mp3')
    assert response.status == 405 and response.getheader('Allow') == 'GET, HEAD'
    assert library.fake.objects['show/one.mp3'] == EPISODE

def test_a_prefix_is_where_the_library_starts(library):
    library.fake.objects['lib/a.mp3'] = b'prefixed'
    library.http.RequestHandlerClass.site = server.Site(bucket='hathor_library', token=TOKEN, prefix='/lib/')
    response, body = library.ask('GET', f'{BASE}/files/a.mp3')
    assert response.status == 200 and body == b'prefixed'

def test_a_store_that_fails_is_a_502(library, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise S3RequestError('HEAD hathor_library/x returned 403', status=403)
    monkeypatch.setattr(server, 'head_object', refuse)
    response, _ = library.ask('GET', f'{BASE}/files/show/one.mp3')
    assert response.status == 502

def test_a_read_that_fails_part_way_drops_the_connection(library, monkeypatch):
    real = library.fake.get_bytes
    def flaky(bucket, name, config=None, start=None, end=None):
        if start:
            raise ObjectStorageException('Error downloading object')
        return real(bucket, name, config, start, end)
    monkeypatch.setattr(server, 'get_bytes', flaky)
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3')
    assert response.status == 200 and (body is None or len(body) < len(EPISODE))

def test_an_object_rewritten_since_the_head_is_not_served_as_complete(library, monkeypatch):
    real = library.fake.get_bytes
    monkeypatch.setattr(server, 'get_bytes', lambda bucket, name, config=None, start=None, end=None: real(bucket, name, config, start, end)[:100])
    response, body = library.ask('GET', f'{BASE}/files/show/one.mp3')
    assert response.status == 200 and (body is None or len(body) < len(EPISODE))

def test_parse_range_with_no_header_is_the_whole_object():
    assert server.parse_range(None, 10) is None
    assert server.parse_range('', 10) is None

def test_the_content_type_prefers_the_extension_then_the_store():
    assert server.content_type_for('a/b.MP3', 'text/plain') == 'audio/mpeg'
    assert server.content_type_for('a/b.unknownext', 'text/plain') == 'text/plain'
    assert server.content_type_for('a/b.unknownext', None) == 'application/octet-stream'

def test_every_request_is_a_span_without_the_key(library, exporters):
    spans, _ = exporters
    library.ask('GET', f'{BASE}/files/show/one.mp3', {'Range': 'bytes=0-9'})
    library.ask('GET', f'{BASE}/files/missing.mp3')
    library.ask('PUT', f'{BASE}/files/show/one.mp3')
    library.ask('GET', f'{BASE}/files/show/one.mp3')
    ranged, missing, refused, whole = request_spans(spans, 4)
    assert ranged.kind == SpanKind.SERVER
    assert dict(ranged.attributes) == {'http.request.method': 'GET', 'http.route': 'files', 'http.response.status_code': 206, 'ranged': True, 'http.response.body.size': 10, 'outcome': 'ok'}
    assert dict(missing.attributes) == {'http.request.method': 'GET', 'http.route': 'files', 'http.response.status_code': 404, 'outcome': 'not_found'}
    assert dict(refused.attributes) == {'http.request.method': 'PUT', 'http.response.status_code': 405, 'outcome': 'method_not_allowed'}
    assert dict(whole.attributes) == {'http.request.method': 'GET', 'http.route': 'files', 'http.response.status_code': 200, 'ranged': False, 'http.response.body.size': len(EPISODE), 'outcome': 'ok'}
    everything = str([(dict(span.attributes), span.name) for span in request_spans(spans, 4)])
    assert 'one.mp3' not in everything and TOKEN not in everything

def test_connections_turned_away_are_warned_about_once(bucket, monkeypatch, caplog):
    monkeypatch.setattr(server, 'head_object', bucket.head_object)
    found = Library(bucket, server.Site(bucket='hathor_library', token=TOKEN), max_connections=1)
    try:
        holder = HTTPConnection('127.0.0.1', found.http.server_port, timeout=5)
        holder.connect()
        with caplog.at_level('WARNING', logger='hathor'):
            for _ in range(3):
                assert found.ask('GET', f'{BASE}/')[0].status == 503
        holder.close()
    finally:
        found.close()
    assert [record.getMessage() for record in caplog.records] == ['Turning connections away with a 503: all 1 are in use']

def test_a_traceparent_from_the_ingress_is_the_parent_of_the_request_span(library, exporters):
    spans, _ = exporters
    trace_id, parent_id = '4bf92f3577b34da6a3ce929d0e0e4736', '00f067aa0ba902b7'
    library.ask('GET', f'{BASE}/index.json', {'traceparent': f'00-{trace_id}-{parent_id}-01'})
    library.ask('GET', f'{BASE}/index.json', {'traceparent': 'nonsense'})
    joined, alone = request_spans(spans, 2)
    assert format(joined.context.trace_id, '032x') == trace_id and format(joined.parent.span_id, '016x') == parent_id
    assert alone.parent is None and alone.context.trace_id != joined.context.trace_id       # a bad header is ignored, not an error

def test_the_user_agent_is_on_the_span_and_not_in_the_log(library, exporters, caplog):
    spans, _ = exporters
    with caplog.at_level('INFO', logger='hathor'):
        library.ask('GET', f'{BASE}/index.json', {'User-Agent': 'tnoff-smoke/hathor'})
        library.ask('GET', f'{BASE}/index.json', {'User-Agent': 'x' * 1000})
    smoke, long = request_spans(spans, 2)
    assert smoke.attributes['user_agent.original'] == 'tnoff-smoke/hathor'
    assert len(long.attributes['user_agent.original']) == 256
    assert 'tnoff-smoke' not in caplog.text

def test_a_failed_request_is_an_error_span_and_a_log(library, exporters, monkeypatch):
    spans, logs = exporters
    def refuse(*_args, **_kwargs):
        raise S3RequestError('HEAD hathor_library/x returned 403', status=403)
    monkeypatch.setattr(server, 'head_object', refuse)
    server.telemetry.attach(server.LOGGER)
    library.ask('GET', f'{BASE}/files/show/one.mp3')
    span, = request_spans(spans, 1)
    assert span.status.status_code == StatusCode.ERROR
    assert dict(span.attributes) == {'http.request.method': 'GET', 'http.route': 'files', 'http.response.status_code': 502, 'outcome': 'store_error'}
    assert span.events[0].name == 'exception'
    get_logger_provider().force_flush()
    assert [(record.log_record.severity_text, record.log_record.body) for record in logs.get_finished_logs()
            if record.log_record.severity_text == 'ERROR'] == [
        ('ERROR', 'The object store answered 403: HEAD hathor_library/x returned 403')]

def test_an_aborted_read_is_an_error_span(library, exporters, monkeypatch):
    spans, _ = exporters
    real = library.fake.get_bytes
    def flaky(bucket, name, config=None, start=None, end=None):
        if start:
            raise ObjectStorageException('Error downloading object')
        return real(bucket, name, config, start, end)
    monkeypatch.setattr(server, 'get_bytes', flaky)
    library.ask('GET', f'{BASE}/files/show/one.mp3')
    span, = request_spans(spans, 1)
    assert span.status.status_code == StatusCode.ERROR
    assert dict(span.attributes) == {'http.request.method': 'GET', 'http.route': 'files', 'http.response.status_code': 200, 'ranged': False, 'http.response.body.size': 4096, 'outcome': 'aborted'}

def test_a_client_that_hangs_up_is_not_an_error_span(library, exporters, monkeypatch):
    spans, _ = exporters
    real = library.fake.get_bytes
    hung_up = threading.Event()
    def wait_for_the_hang_up(bucket, name, config=None, start=None, end=None):
        if start:
            assert hung_up.wait(5)
        return real(bucket, name, config, start, end)
    monkeypatch.setattr(server, 'get_bytes', wait_for_the_hang_up)
    connection = HTTPConnection('127.0.0.1', library.http.server_port, timeout=5)
    connection.request('GET', f'{BASE}/files/show/one.mp3')
    connection.getresponse()
    connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))      # close with a reset
    connection.close()
    hung_up.set()
    span, = request_spans(spans, 1)
    assert span.status.status_code == StatusCode.UNSET
    attributes = dict(span.attributes)
    assert attributes.pop('http.response.body.size') in (0, 4096)
    assert attributes == {'http.request.method': 'GET', 'http.route': 'files', 'http.response.status_code': 200, 'ranged': False, 'outcome': 'client_closed'}
    assert not span.events

def test_a_client_that_stops_reading_is_a_timeout_not_an_error_span(library, exporters, caplog, monkeypatch):
    spans, _ = exporters
    monkeypatch.setattr(server.Handler, 'timeout', 0.3)
    library.fake.objects['big.bin'] = bytes(16 * 1024 * 1024)
    library.fake.modified['big.bin'] = MODIFIED
    caplog.set_level(logging.INFO, logger='hathor')
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)         # a small window, so the server's writes fill up
    client.connect(('127.0.0.1', library.http.server_port))
    try:
        client.sendall(f'GET {BASE}/files/big.bin HTTP/1.1\r\nHost: x\r\n\r\n'.encode())      # and never read the answer
        span, = request_spans(spans, 1)
    finally:
        client.close()
    assert span.status.status_code == StatusCode.UNSET
    attributes = dict(span.attributes)
    assert 0 <= attributes.pop('http.response.body.size') < 16 * 1024 * 1024
    assert attributes == {'http.request.method': 'GET', 'http.route': 'files', 'http.response.status_code': 200, 'ranged': False, 'outcome': 'client_timeout'}
    assert not span.events
    assert any(record.levelno == logging.INFO and record.getMessage().startswith('The client took no bytes for 0.3 seconds')
               for record in caplog.records)

def test_main_serves_until_sigterm(bucket, monkeypatch):
    monkeypatch.setattr(server, 'head_object', bucket.head_object)
    created = []
    real_build = server.build_server
    def build(site, address, port, max_connections):
        created.append((site, address, port, max_connections))
        return real_build(site, address, 0, max_connections)
    monkeypatch.setattr(server, 'build_server', build)
    previous = signal.getsignal(signal.SIGTERM)
    timer = threading.Timer(0.5, signal.raise_signal, [signal.SIGTERM])
    timer.start()
    try:
        result = CliRunner().invoke(server.main, ['--bucket', 'hathor_library', '--token', TOKEN, '--port', '8334', '--chunk-mib', '2',
                                                 '--max-connections', '5'])
    finally:
        timer.cancel()
        signal.signal(signal.SIGTERM, previous)
    assert result.exit_code == 0, result.output
    site, address, port, max_connections = created[0]
    assert (site.bucket, site.token, site.prefix, site.base_path, site.chunk_bytes) == ('hathor_library', TOKEN, '', '/hathor', 2 * 1024 * 1024)
    assert (address, port, max_connections) == ('127.0.0.1', 8334, 5)
    assert site.root == f'/hathor/{TOKEN}/' and FakeBucket

@pytest.mark.parametrize('token', ['', '  ', 'a/b'])
def test_main_refuses_a_token_that_cannot_be_one(token):
    result = CliRunner().invoke(server.main, ['--bucket', 'hathor_library', '--token', token])
    assert result.exit_code == 2 and 'token' in result.output

def test_the_token_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv('HATHOR_TOKEN', raising=False)
    assert CliRunner().invoke(server.main, ['--bucket', 'hathor_library']).exit_code == 2

def test_the_base_path_is_configurable():
    site = server.Site(bucket='b', token='t', base_path='/podcasts/')
    assert site.root == '/podcasts/t/'
    assert server.route_for(site, '/podcasts/t/index.json') == server.Route('index', '.hathor/index.json')
    assert server.route_for(site, '/hathor/t/index.json') is None

def test_a_connection_past_the_limit_is_a_503_and_frees_up(bucket, monkeypatch):
    monkeypatch.setattr(server, 'head_object', bucket.head_object)
    bucket.objects['a'] = b'x'
    found = Library(bucket, server.Site(bucket='hathor_library', token=TOKEN), max_connections=1)
    try:
        holder = HTTPConnection('127.0.0.1', found.http.server_port, timeout=5)
        holder.connect()                                   # takes the one slot and says nothing
        deadline = time.monotonic() + 5
        status = None
        while time.monotonic() < deadline and status != 503:
            response, _ = found.ask('GET', f'{BASE}/files/a')
            status = response.status
            time.sleep(0.01)
        assert status == 503 and response.getheader('Retry-After') == '1'
        holder.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and status != 200:
            status = found.ask('GET', f'{BASE}/files/a')[0].status
            time.sleep(0.01)
        assert status == 200
    finally:
        found.close()

def test_the_log_has_each_request_and_never_the_path(library, caplog):
    with caplog.at_level('INFO', logger='hathor'):
        library.ask('GET', f'{BASE}/files/show/one.mp3', {'Range': 'bytes=0-9'})
        library.ask('GET', f'{BASE}/files/missing.mp3')
        library.ask('GET', '/hathor/wrong/files/show/one.mp3')
        library.ask('GET', f'{BASE}/')
        library.ask('GET', '/_health')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(caplog.records) < 4:
            time.sleep(0.01)
    lines = sorted(record.getMessage().rsplit(' ', 1)[0] for record in caplog.records)
    assert lines == ['GET files 206 10 bytes', 'GET files 404 0 bytes', f'GET page 200 {len(server.page())} bytes', 'GET unknown 404 0 bytes']
    text = ' '.join(record.getMessage() for record in caplog.records)
    assert TOKEN not in text and 'one.mp3' not in text and 'wrong' not in text
