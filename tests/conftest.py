from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_ENDPOINT
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest

from hathor import dbstore as dbstore_module
from hathor import storage as storage_module
from hathor import telemetry
from tests.utils import OTEL_VARIABLES, FakeBucket, reset_otel

S3_ENVIRONMENT = {'AWS_ACCESS_KEY_ID': 'key', 'AWS_SECRET_ACCESS_KEY': 'secret', 'AWS_REGION': 'us-ashburn-1',
                  'AWS_ENDPOINT_URL_S3': 'http://127.0.0.1:8080'}

@pytest.fixture(name='bucket')
def bucket_fixture(monkeypatch):
    '''
    An in-memory bucket behind the s3-client calls hathor.storage makes, with the environment s3-client reads
    '''
    fake = FakeBucket()
    for name in ('upload_file', 'put_bytes', 'get_bytes', 'head_object', 'get_file', 'list_objects', 'delete_file'):
        monkeypatch.setattr(storage_module, name, getattr(fake, name))
        if hasattr(dbstore_module, name):
            monkeypatch.setattr(dbstore_module, name, getattr(fake, name))
    for name, value in S3_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    return fake

@pytest.fixture(autouse=True, name='clean_environment')
def clean_environment_fixture(monkeypatch):
    for name in OTEL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    yield
    reset_otel()

@pytest.fixture(name='metric_reader')
def metric_reader_fixture(monkeypatch):
    '''The reader telemetry uses for metrics when it is set up with an endpoint, in memory instead of exporting'''
    reader = InMemoryMetricReader()
    monkeypatch.setattr(telemetry, '_metric_reader', lambda: reader)
    monkeypatch.setenv(OTEL_EXPORTER_OTLP_ENDPOINT, 'http://collector.invalid:4318')
    telemetry.setup_metrics()
    return reader

@pytest.fixture(name='exporters')
def exporters_fixture(monkeypatch):
    '''Telemetry set up as it is when hathor loads with an endpoint set, the exports kept in memory instead of sent'''
    spans, logs = InMemorySpanExporter(), InMemoryLogRecordExporter()
    monkeypatch.setattr(telemetry, '_span_exporter', lambda: spans)
    monkeypatch.setattr(telemetry, '_log_exporter', lambda: logs)
    monkeypatch.setenv(OTEL_EXPORTER_OTLP_ENDPOINT, 'http://collector.invalid:4318')
    telemetry.setup_otlp()
    return spans, logs
