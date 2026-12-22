from datetime import datetime, timezone
from http.client import HTTPConnection
import signal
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
EPISODE = bytes(range(256)) * 40            # 10240 bytes, so several reads at a chunk of 4096

class Library:
    '''A running server over a FakeBucket, and a way to ask it things'''
    def __init__(self, fake, reader):
        self.fake = fake
        self.http = server.build_server(reader, '127.0.0.1', 0)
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
    found = Library(bucket, server.Reader(bucket='hathor_library', config='config', chunk_bytes=4096))
    yield found
    found.close()

def test_a_file_is_served_whole_in_reads_of_one_chunk(library):
    response, body = library.ask('GET', '/show/one.mp3')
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
    response, body = library.ask('GET', '/show/one.mp3', {'Range': header})
    assert response.status == 206 and body == EPISODE[first:last + 1]
    assert response.getheader('Content-Range') == f'bytes {first}-{last}/{len(EPISODE)}'
    assert response.getheader('Content-Length') == str(last - first + 1)

@pytest.mark.parametrize('header', ['bytes=10240-', 'bytes=20000-30000', 'bytes=-0'])
def test_a_range_past_the_end_is_a_416(library, header):
    response, body = library.ask('GET', '/show/one.mp3', {'Range': header})
    assert response.status == 416 and body == b''
    assert response.getheader('Content-Range') == f'bytes */{len(EPISODE)}'

@pytest.mark.parametrize('header', ['bytes=0-1,5-6', 'items=0-1', 'bytes=5-2', 'bytes=a-b', 'bytes=-', 'bytes=1-x', 'garbage'])
def test_a_range_it_does_not_support_is_ignored(library, header):
    response, body = library.ask('GET', '/show/one.mp3', {'Range': header})
    assert response.status == 200 and body == EPISODE

def test_if_range_with_the_last_modified_keeps_the_range(library):
    response, body = library.ask('GET', '/show/one.mp3', {'Range': 'bytes=0-9', 'If-Range': MODIFIED_HEADER})
    assert response.status == 206 and body == EPISODE[:10]

def test_if_range_with_anything_else_sends_it_all(library):
    response, body = library.ask('GET', '/show/one.mp3', {'Range': 'bytes=0-9', 'If-Range': '"some-etag"'})
    assert response.status == 200 and body == EPISODE

def test_head_has_the_headers_and_reads_no_bytes(library):
    response, body = library.ask('HEAD', '/show/one.mp3')
    assert response.status == 200 and body == b''
    assert response.getheader('Content-Length') == str(len(EPISODE))
    assert not [call for call in library.fake.calls if call[0] == 'get_bytes']

def test_head_of_a_range_says_what_the_get_would(library):
    response, _ = library.ask('HEAD', '/show/one.mp3', {'Range': 'bytes=0-9'})
    assert response.status == 206 and response.getheader('Content-Length') == '10'

def test_an_empty_object_is_a_200_with_no_body(library):
    response, body = library.ask('GET', '/empty.bin')
    assert response.status == 200 and body == b'' and response.getheader('Content-Length') == '0'
    response, _ = library.ask('GET', '/empty.bin', {'Range': 'bytes=0-'})
    assert response.status == 416

def test_the_hidden_directory_is_readable_by_path_and_the_types_are_ours(library):
    response, body = library.ask('GET', '/.hathor/index.json')
    assert (response.status, body, response.getheader('Content-Type')) == (200, b'{"podcasts": []}', 'application/json')
    response, _ = library.ask('GET', '/.hathor/feeds/podcasts.opml')
    assert response.getheader('Content-Type') == 'text/x-opml'

def test_a_key_is_percent_decoded_and_the_query_is_ignored(library):
    response, body = library.ask('GET', '/sp%20ace/%C3%BC.m4a?x=1')
    assert response.status == 200 and body == b'audio' and response.getheader('Content-Type') == 'audio/mp4'

@pytest.mark.parametrize('path', ['/', '/show/', '/missing.mp3', '/show/../x', '/./show/one.mp3', '/%2e%2e/show/one.mp3', '//'])
def test_these_paths_are_a_404(library, path):
    response, body = library.ask('GET', path)
    assert response.status == 404 and body == b''

@pytest.mark.parametrize('method', ['POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS'])
def test_a_verb_that_writes_is_a_405(library, method):
    response, _ = library.ask(method, '/show/one.mp3')
    assert response.status == 405 and response.getheader('Allow') == 'GET, HEAD'
    assert library.fake.objects['show/one.mp3'] == EPISODE

def test_a_prefix_is_where_the_library_starts(library):
    library.fake.objects['lib/a.mp3'] = b'prefixed'
    library.http.RequestHandlerClass.reader = server.Reader(bucket='hathor_library', prefix='/lib/')
    response, body = library.ask('GET', '/a.mp3')
    assert response.status == 200 and body == b'prefixed'

def test_a_store_that_fails_is_a_502(library, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise S3RequestError('HEAD hathor_library/x returned 403', status=403)
    monkeypatch.setattr(server, 'head_object', refuse)
    response, _ = library.ask('GET', '/show/one.mp3')
    assert response.status == 502

def test_a_read_that_fails_part_way_drops_the_connection(library, monkeypatch):
    real = library.fake.get_bytes
    def flaky(bucket, name, config=None, start=None, end=None):
        if start:
            raise ObjectStorageException('Error downloading object')
        return real(bucket, name, config, start, end)
    monkeypatch.setattr(server, 'get_bytes', flaky)
    response, body = library.ask('GET', '/show/one.mp3')
    assert response.status == 200 and (body is None or len(body) < len(EPISODE))

def test_an_object_rewritten_since_the_head_is_not_served_as_complete(library, monkeypatch):
    real = library.fake.get_bytes
    monkeypatch.setattr(server, 'get_bytes', lambda bucket, name, config=None, start=None, end=None: real(bucket, name, config, start, end)[:100])
    response, body = library.ask('GET', '/show/one.mp3')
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
    library.ask('GET', '/show/one.mp3', {'Range': 'bytes=0-9'})
    library.ask('GET', '/missing.mp3')
    library.ask('PUT', '/show/one.mp3')
    library.ask('GET', '/show/one.mp3')
    ranged, missing, refused, whole = request_spans(spans, 4)
    assert ranged.kind == SpanKind.SERVER
    assert dict(ranged.attributes) == {'method': 'GET', 'status': 206, 'ranged': True, 'bytes': 10, 'outcome': 'ok'}
    assert dict(missing.attributes) == {'method': 'GET', 'status': 404, 'outcome': 'not_found'}
    assert dict(refused.attributes) == {'method': 'PUT', 'status': 405, 'outcome': 'method_not_allowed'}
    assert dict(whole.attributes) == {'method': 'GET', 'status': 200, 'ranged': False, 'bytes': len(EPISODE), 'outcome': 'ok'}
    assert 'one.mp3' not in str([dict(span.attributes) for span in request_spans(spans, 4)])

def test_a_failed_request_is_an_error_span_and_a_log(library, exporters, monkeypatch):
    spans, logs = exporters
    def refuse(*_args, **_kwargs):
        raise S3RequestError('HEAD hathor_library/x returned 403', status=403)
    monkeypatch.setattr(server, 'head_object', refuse)
    server.telemetry.attach(server.LOGGER)
    library.ask('GET', '/show/one.mp3')
    span, = request_spans(spans, 1)
    assert span.status.status_code == StatusCode.ERROR
    assert dict(span.attributes) == {'method': 'GET', 'status': 502, 'outcome': 'store_error'}
    assert span.events[0].name == 'exception'
    get_logger_provider().force_flush()
    assert [(record.log_record.severity_text, record.log_record.body) for record in logs.get_finished_logs()] == [
        ('ERROR', 'The object store answered 403: HEAD hathor_library/x returned 403')]
    server.LOGGER.handlers = [handler for handler in server.LOGGER.handlers if not isinstance(handler, server.telemetry.LoggingHandler)]

def test_an_aborted_read_is_an_error_span(library, exporters, monkeypatch):
    spans, _ = exporters
    real = library.fake.get_bytes
    def flaky(bucket, name, config=None, start=None, end=None):
        if start:
            raise ObjectStorageException('Error downloading object')
        return real(bucket, name, config, start, end)
    monkeypatch.setattr(server, 'get_bytes', flaky)
    library.ask('GET', '/show/one.mp3')
    span, = request_spans(spans, 1)
    assert span.status.status_code == StatusCode.ERROR
    assert dict(span.attributes) == {'method': 'GET', 'status': 200, 'ranged': False, 'bytes': 4096, 'outcome': 'aborted'}

def test_main_serves_until_sigterm(bucket, monkeypatch):
    monkeypatch.setattr(server, 'head_object', bucket.head_object)
    created = []
    real_build = server.build_server
    def build(reader, address, port):
        created.append((reader, address, port))
        return real_build(reader, address, 0)
    monkeypatch.setattr(server, 'build_server', build)
    previous = signal.getsignal(signal.SIGTERM)
    timer = threading.Timer(0.5, signal.raise_signal, [signal.SIGTERM])
    timer.start()
    try:
        result = CliRunner().invoke(server.main, ['--bucket', 'hathor_library', '--port', '8334', '--chunk-mib', '2'])
    finally:
        timer.cancel()
        signal.signal(signal.SIGTERM, previous)
    assert result.exit_code == 0, result.output
    reader, address, port = created[0]
    assert (reader.bucket, reader.prefix, reader.chunk_bytes, address, port) == ('hathor_library', '', 2 * 1024 * 1024, '127.0.0.1', 8334)
    assert FakeBucket  # keeps the import used for the fixture type
