'''
A read-only HTTP reader for the library bucket, for nginx to proxy to on loopback

It replaces `rclone serve http` in the hathor-server pod. Every request is a signed read of
Object Storage through s3-client (S3_BACKEND=oci and the pod's resource principal, so no key is
stored), and nothing is cached: a feed or index.json the sync just rewrote is the next thing served
'''
from dataclasses import dataclass
from email.utils import formatdate
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from mimetypes import guess_type
from pathlib import PurePosixPath
import signal
import threading
from urllib.parse import unquote, urlsplit

import click
from opentelemetry.trace import SpanKind, Status, StatusCode
from s3_client import ObjectStorageException, config_from_env, get_bytes, head_object

from hathor import telemetry
from hathor.telemetry import TRACER
from hathor.utils import setup_logger

LOGGER = logging.getLogger('hathor')

# Bytes read from the store at a time. s3-client holds an answer whole in memory, so a file is
# served as a run of ranged reads and a video never sits in memory in one piece
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024
# Seconds a client may go without sending or taking bytes before the connection is dropped
CLIENT_TIMEOUT = 120
# What mimetypes does not know. nginx sets the type of the feeds itself, this is for the files
EXTRA_TYPES = {
    '.opml': 'text/x-opml',
    '.m4a': 'audio/mp4',
    '.opus': 'audio/ogg',
    '.webp': 'image/webp',
    '.mkv': 'video/x-matroska',
}
DEFAULT_TYPE = 'application/octet-stream'
ALLOWED = 'GET, HEAD'
REFUSED_METHODS = ('POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS', 'TRACE', 'CONNECT')

class RangeNotSatisfiable(Exception):
    '''
    The Range header asks for bytes the object does not have
    '''

@dataclass(frozen=True)
class Reader:
    '''
    What the handler reads: the bucket, the optional prefix the library starts at, the s3-client
    configuration (read from the environment when None) and the size of one read
    '''
    bucket: str
    prefix: str = ''
    config: object = None
    chunk_bytes: int = DEFAULT_CHUNK_BYTES

    def object_name(self, key: str) -> str:
        '''
        The object name for a key, which is the url path without its leading slash
        '''
        prefix = self.prefix.strip('/')
        return f'{prefix}/{key}' if prefix else key

def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    '''
    The first and last byte (inclusive) a Range header asks for, None when the whole object is to
    be sent, and RangeNotSatisfiable when it asks for bytes past the end. Only one range of
    `bytes` is supported: a header that is not that (another unit, several ranges, nonsense) is
    ignored, which HTTP allows, and the whole object is sent
    '''
    if not header or not header.startswith('bytes=') or ',' in header:
        return None
    first, _, last = header[len('bytes='):].strip().partition('-')
    if not first.isdigit() and not (first == '' and last.isdigit()):
        return None
    if last and not last.isdigit():
        return None
    if first == '':
        # The last N bytes
        length = int(last)
        if length == 0 or size == 0:
            raise RangeNotSatisfiable()
        return max(size - length, 0), size - 1
    start = int(first)
    if last and int(last) < start:
        return None
    if start >= size:
        raise RangeNotSatisfiable()
    return start, min(int(last), size - 1) if last else size - 1

def content_type_for(key: str, stored: str | None) -> str:
    '''
    The Content-Type of a key: from its extension, else what the store has, else a binary stream
    '''
    suffix = PurePosixPath(key).suffix.lower()
    return EXTRA_TYPES.get(suffix) or guess_type(key)[0] or stored or DEFAULT_TYPE

def key_from_path(path: str) -> str | None:
    '''
    The object key a request path names, or None for one that names no object: nothing after the
    slash, a path that ends in one (there are no directory listings), or one with a . or .. segment
    '''
    key = unquote(urlsplit(path).path).lstrip('/')
    if not key or key.endswith('/') or any(part in ('.', '..') for part in key.split('/')):
        return None
    return key

class Handler(BaseHTTPRequestHandler):
    '''
    GET and HEAD of one object each. Anything else is a 405
    '''
    protocol_version = 'HTTP/1.1'
    server_version = 'hathor-server'
    sys_version = ''
    timeout = CLIENT_TIMEOUT
    reader: Reader = None

    def do_GET(self): #pylint:disable=invalid-name
        '''
        Headers and body of an object
        '''
        self.serve(send_body=True)

    def do_HEAD(self): #pylint:disable=invalid-name
        '''
        The headers a GET would have, and no body
        '''
        self.serve(send_body=False)

    def refuse(self):
        '''
        405 for a verb that would write
        '''
        with self.request_span() as span:
            self.respond(HTTPStatus.METHOD_NOT_ALLOWED, span, 'method_not_allowed', headers={'Allow': ALLOWED})

    def request_span(self):
        '''
        The span of this request, which ends with it
        '''
        return TRACER.start_as_current_span('hathor.server.request', kind=SpanKind.SERVER,
                                            attributes={'method': self.command}, end_on_exit=True)

    def respond(self, status: HTTPStatus, span, outcome: str, headers: dict | None = None):
        '''
        Send an answer with no body, and note how the request ended on its span
        '''
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header('Content-Length', '0')
        self.end_headers()
        span.set_attributes({'status': int(status), 'outcome': outcome})

    def serve(self, send_body: bool):
        '''
        Answer a GET or HEAD for the key in the path
        '''
        with self.request_span() as span:
            key = key_from_path(self.path)
            if key is None:
                self.respond(HTTPStatus.NOT_FOUND, span, 'not_found')
                return
            name = self.reader.object_name(key)
            try:
                info = head_object(self.reader.bucket, name, config=self.reader.config)
            except ObjectStorageException as error:
                self.store_failed(span, error)
                return
            if info is None:
                self.respond(HTTPStatus.NOT_FOUND, span, 'not_found')
                return
            try:
                selected = parse_range(self.headers.get('Range'), info.size)
            except RangeNotSatisfiable:
                self.respond(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, span, 'range_not_satisfiable',
                             headers={'Content-Range': f'bytes */{info.size}'})
                return
            # If-Range names the version the client has; the only validator sent is Last-Modified, so a
            # client holding anything else gets the whole object
            last_modified = formatdate(info.last_modified.timestamp(), usegmt=True) if info.last_modified else None
            if selected and self.headers.get('If-Range') not in (None, last_modified):
                selected = None
            self.send_object(span, name, key, info, selected, last_modified, send_body)

    def send_object(self, span, name, key, info, selected, last_modified, send_body): #pylint:disable=too-many-arguments,too-many-positional-arguments
        '''
        Send the headers, then the body in reads of one chunk each
        '''
        start, end = selected if selected else (0, info.size - 1)
        length = end - start + 1 if info.size else 0
        self.send_response(HTTPStatus.PARTIAL_CONTENT if selected else HTTPStatus.OK)
        self.send_header('Content-Type', content_type_for(key, info.content_type))
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        if selected:
            self.send_header('Content-Range', f'bytes {start}-{end}/{info.size}')
        if last_modified:
            self.send_header('Last-Modified', last_modified)
        self.end_headers()
        span.set_attributes({'status': 206 if selected else 200, 'ranged': bool(selected), 'bytes': 0, 'outcome': 'ok'})
        if not send_body or not length:
            return
        sent = 0
        try:
            while sent < length:
                read_to = min(start + sent + self.reader.chunk_bytes, end + 1) - 1
                chunk = get_bytes(self.reader.bucket, name, config=self.reader.config, start=start + sent, end=read_to)
                if len(chunk) != read_to - (start + sent) + 1:
                    # The object was rewritten after the HEAD, so its size is no longer the one sent
                    raise ObjectStorageException(f'Read of {len(chunk)} bytes where {read_to - (start + sent) + 1} were expected')
                self.wfile.write(chunk)
                sent += len(chunk)
        except (ObjectStorageException, OSError) as error:
            # The status is sent already. Drop the connection so the client sees a short body, not a good one
            self.close_connection = True
            span.set_attribute('outcome', 'aborted')
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            span.record_exception(error)
            LOGGER.warning('Gave up after %s of %s bytes of %s: %s', sent, length, key, error)
        finally:
            span.set_attribute('bytes', sent)

    def store_failed(self, span, error: ObjectStorageException):
        '''
        502: the store could not be asked, or refused the question
        '''
        self.respond(HTTPStatus.BAD_GATEWAY, span, 'store_error')
        span.set_status(Status(StatusCode.ERROR, type(error).__name__))
        span.record_exception(error)
        LOGGER.error('The object store answered %s: %s', error.status, error)

    def log_message(self, format, *args): #pylint:disable=redefined-builtin
        # nginx logs every request; only what went wrong is logged here, by the code above
        pass

for _method in REFUSED_METHODS:
    setattr(Handler, f'do_{_method}', Handler.refuse)

def build_server(reader: Reader, address: str, port: int) -> ThreadingHTTPServer:
    '''
    The server for a reader, listening but not yet serving. A port of 0 picks a free one
    '''
    handler = type('BoundHandler', (Handler,), {'reader': reader})
    server = ThreadingHTTPServer((address, port), handler)
    server.daemon_threads = True
    return server

def stop_on_sigterm(server: ThreadingHTTPServer):
    '''
    Stop serving and return from serve_forever on SIGTERM, so the process exits 0 and the SDK sends
    what is queued as it does. shutdown() waits for the loop, so it cannot run in the handler
    '''
    def handler(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, handler)

@click.command()
@click.option('--bucket', envvar='HATHOR_SERVER_BUCKET', required=True, show_envvar=True,
              help='Bucket the library is in')
@click.option('--prefix', envvar='HATHOR_SERVER_PREFIX', default='', show_envvar=True,
              help='Where the library starts in the bucket, empty for the top')
@click.option('--address', default='127.0.0.1', show_default=True, help='Address to listen on')
@click.option('--port', type=click.IntRange(min=1, max=65535), default=8334, show_default=True)
@click.option('--chunk-mib', type=click.IntRange(min=1), default=DEFAULT_CHUNK_BYTES // 1024 // 1024, show_default=True,
              help='MiB read from the bucket at a time; this much of a file is in memory per connection')
def main(bucket, prefix, address, port, chunk_mib):
    '''
    Serve a bucket read only over HTTP: GET and HEAD of one object per path, Range and Last-Modified
    supported, no directory listings. Credentials are the ones s3-client reads from the environment
    (S3_BACKEND=oci and the resource principal files for Oracle Object Storage)
    '''
    telemetry.attach(setup_logger('hathor', console_logging=True))
    reader = Reader(bucket=bucket, prefix=prefix, config=config_from_env(), chunk_bytes=chunk_mib * 1024 * 1024)
    server = build_server(reader, address, port)
    stop_on_sigterm(server)
    LOGGER.info('Serving bucket %s on %s:%s', bucket, address, port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
