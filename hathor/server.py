'''
The whole of the podcast site: the link page, the files, the feeds and index.json, read from the library bucket

It replaces nginx and its `rclone serve http` sidecar in the hathor-server pod. Everything is under
`<base path>/<token>/`, and the token is the only authentication: any other path is a 404. Every read is
a signed request to Object Storage through s3-client (S3_BACKEND=oci and the pod's resource principal, so
no key is stored), and nothing is cached: a feed or index.json the sync just rewrote is the next thing
served

    <base>/<token>/               the link page
    <base>/<token>/index.json     .hathor/index.json
    <base>/<token>/files/<key>    the library, except .hathor/
    <base>/<token>/feeds/<name>   .hathor/feeds/<name>
    /_health                      200 for the probes, outside the token

Nothing here logs or records a path: the token is in it
'''
from collections import namedtuple
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from email.utils import formatdate
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import logging
from mimetypes import guess_type
from pathlib import PurePosixPath
import signal
import threading
import time
from urllib.parse import unquote, urlsplit

import click
from opentelemetry import metrics
from opentelemetry.trace import SpanKind, Status, StatusCode
from s3_client import ObjectStorageException, config_from_env, get_bytes, head_object

from hathor import telemetry
from hathor.telemetry import TRACER
from hathor.utils import setup_logger

LOGGER = logging.getLogger('hathor')

# Bytes read from the store at a time. s3-client holds an answer whole in memory, so a file is
# served as a run of ranged reads and a video never sits in memory in one piece
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024
# Connections served at once; the next one is told 503. A thread each, and a slow client holds its thread
DEFAULT_MAX_CONNECTIONS = 64
# Seconds a client may go without sending or taking bytes before the connection is dropped
CLIENT_TIMEOUT = 60
# What mimetypes does not know
EXTRA_TYPES = {
    '.opml': 'text/x-opml',
    '.m4a': 'audio/mp4',
    '.opus': 'audio/ogg',
    '.webp': 'image/webp',
    '.mkv': 'video/x-matroska',
}
# What each feeds/ file is served as, by extension: the feeds, the opml and the artwork
FEED_TYPES = {
    '.xml': 'application/rss+xml',
    '.opml': 'text/x-opml',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
}
DEFAULT_TYPE = 'application/octet-stream'
ALLOWED = 'GET, HEAD'
REFUSED_METHODS = ('POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS', 'TRACE', 'CONNECT')
# Where hathor index writes the index and the feeds, inside the library
HIDDEN = '.hathor'
INDEX_OBJECT = f'{HIDDEN}/index.json'
FEEDS_PREFIX = f'{HIDDEN}/feeds/'
NO_STORE = {'Cache-Control': 'no-store'}
NO_INDEX = {'X-Robots-Tag': 'noindex, nofollow'}
HEALTH_PATH = '/_health'
# Attribute names are OpenTelemetry's HTTP semantic conventions where it has one
METHOD, ROUTE, STATUS, SIZE = 'http.request.method', 'http.route', 'http.response.status_code', 'http.response.body.size'
# Seconds. The conventions' buckets, then longer ones: a download on a phone takes minutes
DURATION_BUCKETS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 1800]
SIZE_BUCKETS = [1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9]
# Seconds between the warnings about connections turned away, which could be as many as are attempted
REJECTED_LOG_INTERVAL = 60

Instruments = namedtuple('Instruments', ['duration', 'size', 'active', 'rejected'])

def instruments() -> Instruments:
    '''
    The metrics of the server, from the global meter provider as it is now (a no-op without one, which
    is what a server with no endpoint set gets). The SDK hands back the same instrument for the same name
    '''
    meter = metrics.get_meter('hathor')
    return Instruments(
        duration=meter.create_histogram('http.server.request.duration', unit='s', description='How long a request took to answer, '
                                        'the whole body included', explicit_bucket_boundaries_advisory=DURATION_BUCKETS),
        size=meter.create_histogram('http.server.response.body.size', unit='By', description='Bytes of body sent in answer',
                                    explicit_bucket_boundaries_advisory=SIZE_BUCKETS),
        active=meter.create_up_down_counter('http.server.active_requests', unit='{request}', description='Requests being answered'),
        rejected=meter.create_counter('hathor.server.rejected_connections', unit='{connection}',
                                      description='Connections answered 503 because --max-connections were in use'))

class RangeNotSatisfiable(Exception):
    '''
    The Range header asks for bytes the object does not have
    '''

@dataclass(frozen=True)
class Site:
    '''
    What the handler serves: the bucket, the optional prefix the library starts at, the token and the
    path before it, the s3-client configuration (read from the environment when None) and the size of
    one read
    '''
    bucket: str
    token: str
    prefix: str = ''
    base_path: str = '/hathor'
    config: object = None
    chunk_bytes: int = DEFAULT_CHUNK_BYTES

    def object_name(self, key: str) -> str:
        '''
        The object name for a key in the library
        '''
        prefix = self.prefix.strip('/')
        return f'{prefix}/{key}' if prefix else key

    @property
    def root(self) -> str:
        '''
        The path everything is under, with its trailing slash
        '''
        return f'{self.base_path.rstrip("/")}/{self.token}/'

@dataclass(frozen=True)
class Route:
    '''
    What a path asks for: `name` is page, index, files, feeds or health, and `key` the object in the library
    (None for the page and health)
    '''
    name: str
    key: str | None = None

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
    The Content-Type of a library key: from its extension, else what the store has, else a binary stream
    '''
    suffix = PurePosixPath(key).suffix.lower()
    return EXTRA_TYPES.get(suffix) or guess_type(key)[0] or stored or DEFAULT_TYPE

def key_from_path(path: str) -> str | None:
    '''
    The key a path under files/ names, or None for one that names nothing: no key, one that ends in a
    slash (there are no directory listings), starts with one, or has a . or .. segment
    '''
    key = unquote(path)
    if not key or key.startswith('/') or key.endswith('/') or any(part in ('.', '..') for part in key.split('/')):
        return None
    return key

def files_route(rest: str) -> Route | None:
    '''
    The route for what follows files/: any key of the library but those in .hathor/
    '''
    key = key_from_path(rest)
    return None if key is None or key.split('/')[0] == HIDDEN else Route('files', key)

def feeds_route(rest: str) -> Route | None:
    '''
    The route for what follows feeds/: one file of .hathor/feeds/
    '''
    name = key_from_path(rest)
    return None if name is None or '/' in name else Route('feeds', f'{FEEDS_PREFIX}{name}')

def route_for(site: Site, path: str) -> Route | None:
    '''
    What a request path asks for, or None when it is none of the site's: a wrong token, an unknown
    place, and anything in .hathor/ outside of index.json and feeds/. The token is compared in
    constant time
    '''
    path = urlsplit(path).path
    root = site.root
    if path == HEALTH_PATH:
        return Route('health')
    if not compare_digest(path[:len(root)].encode(), root.encode()):
        return None
    rest = path[len(root):]
    fixed = {'': Route('page'), 'index.json': Route('index', INDEX_OBJECT)}
    if rest in fixed:
        return fixed[rest]
    for prefix, build in (('files/', files_route), ('feeds/', feeds_route)):
        if rest.startswith(prefix):
            return build(rest[len(prefix):])
    return None

def page() -> bytes:
    '''
    The link page, which fetches index.json relative to itself
    '''
    return resources.files('hathor').joinpath('server_page.html').read_bytes()

class Handler(BaseHTTPRequestHandler):
    '''
    GET and HEAD of the site. Anything else is a 405
    '''
    protocol_version = 'HTTP/1.1'
    server_version = 'hathor-server'
    sys_version = ''
    timeout = CLIENT_TIMEOUT
    site: Site = None

    def setup(self):
        super().setup()
        self.noted = {}

    def note(self, span, attributes: dict):
        '''
        Put attributes on the span, and keep them for the metrics and the log line
        '''
        span.set_attributes(attributes)
        self.noted.update(attributes)

    def do_GET(self): #pylint:disable=invalid-name
        '''
        Headers and body of what the path asks for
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
        with self.observe() as span:
            self.respond(HTTPStatus.METHOD_NOT_ALLOWED, span, 'method_not_allowed', headers={'Allow': ALLOWED})

    @contextmanager
    def observe(self):
        '''
        One request: its span, its metrics (how long, how big, how many at once) and its log line, which has the
        route and never the path, since the token is in it. What happened is what the handler noted on the way
        '''
        self.noted = {}
        started = time.monotonic()
        used = instruments()
        used.active.add(1, {METHOD: self.command})
        try:
            with TRACER.start_as_current_span('hathor.server.request', kind=SpanKind.SERVER, attributes={METHOD: self.command}) as span:
                yield span
        finally:
            used.active.add(-1, {METHOD: self.command})
            elapsed = time.monotonic() - started
            labels = {METHOD: self.command, ROUTE: self.noted.get(ROUTE, 'unknown'), STATUS: self.noted.get(STATUS, 0)}
            used.duration.record(elapsed, labels)
            used.size.record(self.noted.get(SIZE, 0), labels)
            LOGGER.info('%s %s %s %s bytes %.3fs', self.command, labels[ROUTE], labels[STATUS], self.noted.get(SIZE, 0), elapsed)

    def respond(self, status: HTTPStatus, span, outcome: str, headers: dict | None = None):
        '''
        Send an answer with no body, and note how the request ended on its span
        '''
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header('Content-Length', '0')
        self.end_headers()
        self.note(span, {STATUS: int(status), 'outcome': outcome})

    def serve(self, send_body: bool):
        '''
        Answer a GET or HEAD
        '''
        route = route_for(self.site, self.path)
        if route is not None and route.name == 'health':
            # The probes: no span, metric or log line, every few seconds
            self.send_bytes(b'ok\n', 'text/plain', {}, send_body)
            return
        with self.observe() as span:
            self.note(span, {ROUTE: route.name if route else 'unknown'})
            if route is None:
                self.respond(HTTPStatus.NOT_FOUND, span, 'not_found')
            elif route.name == 'page':
                body = page()
                self.send_bytes(body, 'text/html; charset=utf-8', {**NO_STORE, **NO_INDEX}, send_body)
                self.note(span, {STATUS: 200, 'outcome': 'ok', 'ranged': False, SIZE: len(body) if send_body else 0})
            else:
                self.serve_object(span, route, send_body)

    def send_bytes(self, body: bytes, content_type: str, headers: dict, send_body: bool):
        '''
        Send a small 200 held in memory
        '''
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def serve_object(self, span, route: Route, send_body: bool):
        '''
        Answer for an object of the library: 404 without one, 416 for a range past its end
        '''
        name = self.site.object_name(route.key)
        try:
            info = head_object(self.site.bucket, name, config=self.site.config)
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
        self.send_object(span, name, route, info, selected, last_modified, send_body)

    def send_object(self, span, name, route, info, selected, last_modified, send_body): #pylint:disable=too-many-arguments,too-many-positional-arguments
        '''
        Send the headers, then the body in reads of one chunk each
        '''
        start, end = selected if selected else (0, info.size - 1)
        length = end - start + 1 if info.size else 0
        if route.name == 'feeds':
            content_type = FEED_TYPES.get(PurePosixPath(route.key).suffix.lower(), DEFAULT_TYPE)
        else:
            content_type = content_type_for(route.key, info.content_type)
        self.send_response(HTTPStatus.PARTIAL_CONTENT if selected else HTTPStatus.OK)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        if selected:
            self.send_header('Content-Range', f'bytes {start}-{end}/{info.size}')
        if last_modified:
            self.send_header('Last-Modified', last_modified)
        # The index and the feeds are rewritten every hour; the files never are
        for header, value in {**NO_INDEX, **(NO_STORE if route.name in ('index', 'feeds') else {})}.items():
            self.send_header(header, value)
        self.end_headers()
        self.note(span, {STATUS: 206 if selected else 200, 'ranged': bool(selected), SIZE: 0, 'outcome': 'ok'})
        if not send_body or not length:
            return
        sent = 0
        try:
            while sent < length:
                read_to = min(start + sent + self.site.chunk_bytes, end + 1) - 1
                chunk = get_bytes(self.site.bucket, name, config=self.site.config, start=start + sent, end=read_to)
                if len(chunk) != read_to - (start + sent) + 1:
                    # The object was rewritten after the HEAD, so its size is no longer the one sent
                    raise ObjectStorageException(f'Read of {len(chunk)} bytes where {read_to - (start + sent) + 1} were expected')
                self.wfile.write(chunk)
                sent += len(chunk)
        except (ObjectStorageException, OSError) as error:
            # The status is sent already. Drop the connection so the client sees a short body, not a good one
            self.close_connection = True
            self.note(span, {'outcome': 'aborted'})
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            span.record_exception(error)
            LOGGER.warning('Gave up after %s of %s bytes of a %s: %s', sent, length, route.name, error)
        finally:
            self.note(span, {SIZE: sent})

    def store_failed(self, span, error: ObjectStorageException):
        '''
        502: the store could not be asked, or refused the question
        '''
        self.respond(HTTPStatus.BAD_GATEWAY, span, 'store_error')
        span.set_status(Status(StatusCode.ERROR, type(error).__name__))
        span.record_exception(error)
        LOGGER.error('The object store answered %s: %s', error.status, error)

    def log_message(self, format, *args): #pylint:disable=redefined-builtin
        # Every request is logged by serve, without its path
        pass

for _method in REFUSED_METHODS:
    setattr(Handler, f'do_{_method}', Handler.refuse)

class Server(ThreadingHTTPServer):
    '''
    A thread per connection, up to `max_connections`: a connection past that is answered 503 at once,
    so slow or idle clients cannot make a thread each without end
    '''
    daemon_threads = True

    def __init__(self, address, handler, max_connections: int = DEFAULT_MAX_CONNECTIONS):
        super().__init__(address, handler)
        self.max_connections = max_connections
        self.active = 0
        self.last_warned = -REJECTED_LOG_INTERVAL
        self.lock = threading.Lock()

    def process_request(self, request, client_address):
        with self.lock:
            full = self.active >= self.max_connections
            if not full:
                self.active += 1
        if full:
            self.note_rejected()
            with suppress(OSError):
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def note_rejected(self):
        '''
        Count a connection turned away, and say so in the log at most once in REJECTED_LOG_INTERVAL seconds
        '''
        instruments().rejected.add(1)
        now = time.monotonic()
        if now - self.last_warned >= REJECTED_LOG_INTERVAL:
            self.last_warned = now
            LOGGER.warning('Turning connections away with a 503: all %s are in use', self.max_connections)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.lock:
                self.active -= 1

def build_server(site: Site, address: str, port: int, max_connections: int = DEFAULT_MAX_CONNECTIONS) -> Server:
    '''
    The server for a site, listening but not yet serving. A port of 0 picks a free one
    '''
    handler = type('BoundHandler', (Handler,), {'site': site})
    return Server((address, port), handler, max_connections)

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
@click.option('--token', envvar='HATHOR_TOKEN', required=True, show_envvar=True,
              help='The url token: the site answers only under <base path>/<token>/. Prefer the environment: '
                   'a flag is visible in the process list')
@click.option('--base-path', envvar='HATHOR_SERVER_BASE_PATH', default='/hathor', show_default=True, show_envvar=True,
              help='The path before the token')
@click.option('--address', default='127.0.0.1', show_default=True, help='Address to listen on')
@click.option('--port', type=click.IntRange(min=1, max=65535), default=8080, show_default=True)
@click.option('--chunk-mib', type=click.IntRange(min=1), default=DEFAULT_CHUNK_BYTES // 1024 // 1024, show_default=True,
              help='MiB read from the bucket at a time; this much of a file is in memory per download')
@click.option('--max-connections', type=click.IntRange(min=1), default=DEFAULT_MAX_CONNECTIONS, show_default=True,
              help='Connections served at once; one more is answered 503')
def main(bucket, prefix, token, base_path, address, port, chunk_mib, max_connections): #pylint:disable=too-many-arguments,too-many-positional-arguments
    '''
    Serve the podcast site read only: the link page, index.json, the feeds and the library's files under
    <base path>/<token>/, from a bucket. GET and HEAD only, Range and Last-Modified supported, no directory
    listings. Credentials are the ones s3-client reads from the environment (S3_BACKEND=oci and the
    resource principal files for Oracle Object Storage)
    '''
    if not token.strip() or '/' in token:
        raise click.BadParameter('must be set and have no slash in it', param_hint='--token')
    telemetry.attach(setup_logger('hathor', console_logging=True))
    telemetry.setup_metrics()
    site = Site(bucket=bucket, token=token, prefix=prefix, base_path=base_path, config=config_from_env(),
                chunk_bytes=chunk_mib * 1024 * 1024)
    server = build_server(site, address, port, max_connections)
    stop_on_sigterm(server)
    LOGGER.info('Serving bucket %s on %s:%s', bucket, address, port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
