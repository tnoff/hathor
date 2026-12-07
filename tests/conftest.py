import pytest

from hathor import dbstore as dbstore_module
from hathor import storage as storage_module
from tests.utils import FakeBucket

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
