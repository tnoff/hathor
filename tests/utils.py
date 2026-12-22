from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile
import os
import random
import string

from hashlib import md5

from opentelemetry import logs as otel_logs, metrics, trace
from opentelemetry.environment_variables import OTEL_LOGS_EXPORTER, OTEL_METRICS_EXPORTER, OTEL_TRACES_EXPORTER
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.logs import get_logger_provider
from opentelemetry.sdk.environment_variables import (
    OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_EXPORTER_OTLP_LOGS_ENDPOINT, OTEL_EXPORTER_OTLP_TIMEOUT,
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT, OTEL_EXPORTER_OTLP_TRACES_TIMEOUT, OTEL_EXPORTER_OTLP_LOGS_TIMEOUT,
    OTEL_EXPORTER_OTLP_METRICS_ENDPOINT, OTEL_EXPORTER_OTLP_METRICS_TIMEOUT,
    OTEL_RESOURCE_ATTRIBUTES, OTEL_SDK_DISABLED, OTEL_SERVICE_NAME)
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from s3_client import ObjectInfo, ObjectStorageException, PreconditionFailed, S3RequestError

from hathor import telemetry

FIXTURES_DIR = Path(__file__).parent / 'fixtures'

OTEL_VARIABLES = (OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_EXPORTER_OTLP_LOGS_ENDPOINT, OTEL_EXPORTER_OTLP_TRACES_ENDPOINT,
                  OTEL_SDK_DISABLED, OTEL_LOGS_EXPORTER, OTEL_TRACES_EXPORTER, OTEL_SERVICE_NAME,
                  OTEL_RESOURCE_ATTRIBUTES, OTEL_EXPORTER_OTLP_TIMEOUT, OTEL_EXPORTER_OTLP_LOGS_TIMEOUT,
                  OTEL_EXPORTER_OTLP_TRACES_TIMEOUT, OTEL_EXPORTER_OTLP_METRICS_ENDPOINT, OTEL_EXPORTER_OTLP_METRICS_TIMEOUT,
                  OTEL_METRICS_EXPORTER)

def exported(spans, *prefixes):
    '''The exported spans, in order, whose name starts with one of the prefixes, once the SDK has flushed'''
    trace.get_tracer_provider().force_flush()
    return [span for span in spans.get_finished_spans() if span.name.startswith(prefixes)]

def finished(spans):
    '''The exported spans by name, once the SDK has flushed what it was holding'''
    trace.get_tracer_provider().force_flush()
    return {span.name: span for span in spans.get_finished_spans()}

def reset_otel():
    '''
    Put OpenTelemetry back as if nothing had set it up. The API lets a provider be set once per
    process, which is right for hathor and wrong for a test suite
    '''
    for provider in (trace.get_tracer_provider(), get_logger_provider(), metrics.get_meter_provider()):
        if isinstance(provider, (TracerProvider, LoggerProvider, MeterProvider)):
            provider.shutdown()
    for instrumentor in (RequestsInstrumentor(), SQLAlchemyInstrumentor()):
        if instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.uninstrument()
    trace._TRACER_PROVIDER = None #pylint:disable=protected-access
    trace._TRACER_PROVIDER_SET_ONCE._done = False #pylint:disable=protected-access
    otel_logs._internal._LOGGER_PROVIDER = None #pylint:disable=protected-access
    otel_logs._internal._LOGGER_PROVIDER_SET_ONCE._done = False #pylint:disable=protected-access
    metrics._internal._METER_PROVIDER = None #pylint:disable=protected-access
    metrics._internal._METER_PROVIDER_SET_ONCE._done = False #pylint:disable=protected-access
    metrics._internal._PROXY_METER_PROVIDER = metrics._internal._ProxyMeterProvider() #pylint:disable=protected-access
    telemetry.TRACER._real_tracer = None #pylint:disable=protected-access

def random_string(prefix: str = '', suffix: str = '', length: int = 10):
    chars = string.ascii_lowercase + string.digits
    tempy = ''.join(random.choice(chars) for _ in range(length))
    return prefix + tempy + suffix

def fake_download(source, size=123):
    '''
    A stand in for a manager's episode_download: writes a copy of source where the real one
    would (at the prefix it is given, in the directory the client downloads into)
    '''
    def download(_url, prefix):
        target = Path(f'{prefix}{Path(source).suffix}')
        copyfile(source, target)
        return target, size
    return download

@contextmanager
def temp_audio_file(suffix='.mp3'):
    src = FIXTURES_DIR / f'test_audio{suffix}'
    with NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
        copyfile(src, temp_file.name)
    try:
        yield temp_file.name
    finally:
        try:
            os.unlink(temp_file.name)
        except FileNotFoundError:
            pass

@contextmanager
def temp_image_file(suffix='.jpg'):
    src = FIXTURES_DIR / f'test_image{suffix}'
    with NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
        copyfile(src, temp_file.name)
    try:
        yield temp_file.name
    finally:
        try:
            os.unlink(temp_file.name)
        except FileNotFoundError:
            pass


class FakeYoutubeDL():
    '''
    Stands in for an open YoutubeDL: extract_info(download=False) answers with `info`,
    process_ie_result(info, download=True) with a finished download of `path`.
    `calls` records both, so a test can see what was (not) downloaded
    '''
    def __init__(self, info, path):
        self.info = info
        self.path = path
        self.calls = []

    def extract_info(self, url, download=True):
        self.calls.append(('extract_info', url, download))
        return self.info

    def process_ie_result(self, info, download=True):
        self.calls.append(('process_ie_result', info, download))
        return {'requested_downloads': [{'filepath': self.path}]}

    @contextmanager
    def opened(self, _options=None):
        yield self


class FakeBucket:
    '''
    An in-memory bucket behind the s3-client functions hathor.storage calls
    '''
    def __init__(self):
        self.objects = {}
        self.content_types = {}
        self.modified = {}
        self.calls = []

    @staticmethod
    def etag(data):
        return f'"{md5(data).hexdigest()}"'

    def upload_file(self, bucket, path, name, config=None, if_match=None):
        self.calls.append(('upload_file', bucket, name, config))
        if if_match is not None and self.etag(self.objects.get(name, b'')) != if_match:
            raise PreconditionFailed(f'upload {name}: ETag is not {if_match}')
        self.objects[name] = Path(path).read_bytes()
        self.modified[name] = datetime.now(timezone.utc)

    def put_bytes(self, bucket, name, data, config=None, content_type=None):
        self.calls.append(('put_bytes', bucket, name, config))
        self.content_types[name] = content_type
        self.objects[name] = data
        self.modified[name] = datetime.now(timezone.utc)

    def get_bytes(self, bucket, name, config=None, start=None, end=None):
        self.calls.append(('get_bytes', bucket, name, config))
        if name not in self.objects:
            error = ObjectStorageException(f'Error downloading object: {name}')
            error.__cause__ = S3RequestError('GET returned 404 NoSuchKey', status=404, code='NoSuchKey')
            raise error
        return self.objects[name][start or 0:None if end is None else end + 1]

    def head_object(self, bucket, name, config=None):
        self.calls.append(('head_object', bucket, name, config))
        if name not in self.objects:
            return None
        return ObjectInfo(size=len(self.objects[name]), etag=self.etag(self.objects[name]), last_modified=None, content_type=None)

    def get_file(self, bucket, name, path, config=None):
        self.calls.append(('get_file', bucket, name, config))
        Path(path).write_bytes(self.objects[name])
        return True

    def list_objects(self, bucket, prefix, config=None):
        self.calls.append(('list_objects', bucket, prefix, config))
        return [{'key': name, 'size': len(self.objects[name]), 'last_modified': self.modified.get(name, datetime.now(timezone.utc))}
                for name in sorted(self.objects) if name.startswith(prefix)]

    def delete_file(self, bucket, name, config=None):
        self.calls.append(('delete_file', bucket, name, config))
        del self.objects[name]
        return True
