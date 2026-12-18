from pathlib import Path

import pytest
from s3_client import ObjectStorageException, OciConfig, S3RequestError

from hathor import storage as storage_module
from hathor.exc import HathorException
from hathor.storage import S3Storage
from tests.utils import exported

@pytest.fixture(name='library')
def library_fixture(tmp_path):
    root = tmp_path / 'library'
    root.mkdir()
    return root

@pytest.fixture(name='storage')
def storage_fixture(library, tmp_path):
    return S3Storage('media', prefix='/hathor/', root=library, scratch=tmp_path / 'scratch')

def test_a_bucket_is_required():
    with pytest.raises(HathorException, match='needs a bucket'):
        S3Storage('')

def test_keys_under_the_root_are_relative_and_others_stay_absolute(storage, library, tmp_path):
    assert storage.key_from_path(library / 'show' / 'a.mp3') == 'show/a.mp3'
    assert storage.key_from_path(library) == '.'
    assert storage.key_from_path(Path('show/a.mp3')) == 'show/a.mp3'
    assert storage.key_from_path(Path('show/../a.mp3')) == 'a.mp3'
    assert storage.key_from_path(Path('../a.mp3')) == '../a.mp3'
    assert storage.key_from_path(tmp_path / 'elsewhere' / 'a.mp3') == str(tmp_path / 'elsewhere' / 'a.mp3')

def test_without_a_root_a_relative_path_is_still_a_key(tmp_path):
    storage = S3Storage('media')
    assert storage.key_from_path(Path('show/a.mp3')) == 'show/a.mp3'
    assert storage.key_from_path(tmp_path / 'a.mp3') == str(tmp_path / 'a.mp3')

def test_public_key_is_only_for_keys_inside_the_library(storage):
    assert storage.public_key('show/a.mp3') == 'show/a.mp3'
    assert storage.public_key('show/./b/../a.mp3') == 'show/a.mp3'
    assert storage.public_key('/etc/a.mp3') is None
    assert storage.public_key('../a.mp3') is None
    assert storage.public_key('..') is None

def test_canonical_and_parent_use_the_normal_spelling(storage):
    assert storage.canonical('show/./a.mp3') == 'show/a.mp3'
    assert storage.canonical('/etc/a.mp3') == '/etc/a.mp3'
    assert storage.parent_key('show/./a.mp3') == 'show'
    assert storage.parent_key('a.mp3') == '.'

def test_there_is_no_staging_directory_and_directories_cost_nothing(storage, bucket):
    assert storage.staging_path('show') is None
    storage.ensure_directory('show')
    assert not bucket.calls

def test_put_file_uploads_under_the_prefix_and_removes_the_local_file(storage, bucket, tmp_path):
    source = tmp_path / 'a.mp3'
    source.write_bytes(b'audio')
    storage.put_file(source, 'show/a.mp3')
    assert bucket.objects == {'hathor/show/a.mp3': b'audio'}
    assert not source.exists()

def test_no_prefix_puts_keys_at_the_top_of_the_bucket(bucket, library):
    S3Storage('media', root=library).write_bytes('show/a.txt', b'x')
    assert list(bucket.objects) == ['show/a.txt']

@pytest.mark.usefixtures('bucket')
def test_a_failed_upload_keeps_the_local_file(storage, monkeypatch, tmp_path):
    def broken(*_args, **_kwargs):
        raise ObjectStorageException('boom')
    monkeypatch.setattr(storage_module, 'upload_file', broken)
    source = tmp_path / 'a.mp3'
    source.write_bytes(b'audio')
    with pytest.raises(ObjectStorageException):
        storage.put_file(source, 'show/a.mp3')
    assert source.exists()

@pytest.mark.parametrize('key', ['/etc/a.mp3', '../a.mp3', '.'])
def test_a_key_outside_the_library_cannot_be_stored(storage, bucket, key):
    with pytest.raises(HathorException, match='not inside the library'):
        storage.write_bytes(key, b'x')
    assert not bucket.objects

@pytest.mark.usefixtures('bucket')
def test_write_and_read_bytes(storage):
    storage.write_bytes('images/1.jpg', b'jpeg')
    assert storage.read_bytes('images/1.jpg') == b'jpeg'

@pytest.mark.usefixtures('bucket')
def test_reading_a_missing_key_is_file_not_found(storage):
    with pytest.raises(FileNotFoundError):
        storage.read_bytes('images/1.jpg')

def test_other_read_failures_are_not_hidden(storage, monkeypatch):
    def broken(*_args, **_kwargs):
        raise ObjectStorageException('store is down')
    monkeypatch.setattr(storage_module, 'get_bytes', broken)
    with pytest.raises(ObjectStorageException, match='store is down'):
        storage.read_bytes('images/1.jpg')

def test_a_read_failure_that_is_not_a_missing_key_is_not_file_not_found(storage, monkeypatch):
    def forbidden(*_args, **_kwargs):
        error = ObjectStorageException('Error downloading object')
        error.__cause__ = S3RequestError('GET returned 403', status=403)
        raise error
    monkeypatch.setattr(storage_module, 'get_bytes', forbidden)
    with pytest.raises(ObjectStorageException):
        storage.read_bytes('images/1.jpg')

@pytest.mark.usefixtures('bucket')
def test_exists_and_size(storage):
    storage.write_bytes('show/a.mp3', b'12345')
    assert storage.exists('show/a.mp3')
    assert not storage.exists('show/b.mp3')
    assert storage.size('show/a.mp3') == 5

def test_an_absolute_key_does_not_exist_in_the_bucket(storage, bucket):
    assert not storage.exists('/old/place/a.mp3')
    assert not bucket.calls

@pytest.mark.usefixtures('bucket')
def test_size_of_a_missing_key_is_file_not_found(storage):
    with pytest.raises(FileNotFoundError):
        storage.size('show/a.mp3')

def test_delete_removes_the_object_and_a_missing_one_is_file_not_found(storage, bucket):
    storage.write_bytes('show/a.mp3', b'x')
    storage.delete('show/a.mp3')
    assert not bucket.objects
    with pytest.raises(FileNotFoundError):
        storage.delete('show/a.mp3')
    assert ('delete_file',) not in [call[:1] for call in bucket.calls[-1:]]

def test_delete_tree_removes_only_that_directory(storage, bucket):
    for key in ('show/a.mp3', 'show/sub/b.mp3', 'show2/c.mp3', 'other/d.mp3'):
        storage.write_bytes(key, b'x')
    storage.delete_tree('show')
    assert sorted(bucket.objects) == ['hathor/other/d.mp3', 'hathor/show2/c.mp3']

def test_delete_tree_will_not_empty_the_whole_library(storage, bucket):
    storage.write_bytes('show/a.mp3', b'x')
    with pytest.raises(HathorException, match='not inside the library'):
        storage.delete_tree('.')
    assert bucket.objects

def test_move_copies_through_scratch_and_deletes_the_source(storage, bucket, tmp_path):
    storage.write_bytes('show/a.mp3', b'audio')
    storage.move('show/a.mp3', 'renamed/b.mp3')
    assert bucket.objects == {'hathor/renamed/b.mp3': b'audio'}
    assert not any((tmp_path / 'scratch').iterdir())

def test_move_without_a_scratch_directory_uses_the_system_temp(bucket, library):
    storage = S3Storage('media', root=library)
    storage.write_bytes('a.mp3', b'audio')
    storage.move('a.mp3', 'b.mp3')
    assert bucket.objects == {'b.mp3': b'audio'}

def test_move_onto_itself_does_nothing(storage, bucket):
    storage.write_bytes('a.mp3', b'audio')
    bucket.calls.clear()
    storage.move('a.mp3', './a.mp3')
    assert not bucket.calls

@pytest.mark.usefixtures('bucket')
def test_move_of_a_missing_key_is_file_not_found(storage):
    with pytest.raises(FileNotFoundError):
        storage.move('a.mp3', 'b.mp3')

@pytest.mark.usefixtures('bucket')
def test_from_options_builds_from_the_environment_and_overrides(library):
    plain = S3Storage.from_options({'bucket': 'media'}, root=library)
    assert (plain.bucket, plain.prefix, plain.root) == ('media', '', library)
    assert plain.config.endpoint == 'http://127.0.0.1:8080'
    assert plain.config.region == 'us-ashburn-1'
    over = S3Storage.from_options({'bucket': 'media', 'prefix': 'p', 'endpoint': 'http://store:9000', 'region': 'eu-1'})
    assert (over.prefix, over.config.endpoint, over.config.region) == ('p', 'http://store:9000', 'eu-1')
    assert over.config.access_key_id == 'key'

def test_from_options_builds_an_oci_config_when_the_backend_is_oci(monkeypatch):
    for name, value in {'S3_BACKEND': 'oci', 'OCI_NAMESPACE': 'ns', 'OCI_RESOURCE_PRINCIPAL_REGION': 'us-sanjose-1',
                        'OCI_RESOURCE_PRINCIPAL_RPST': '/rpst', 'OCI_RESOURCE_PRINCIPAL_PRIVATE_PEM': '/pem'}.items():
        monkeypatch.setenv(name, value)
    plain = S3Storage.from_options({'bucket': 'media'})
    assert isinstance(plain.config, OciConfig)
    assert (plain.config.namespace, plain.config.region) == ('ns', 'us-sanjose-1')
    assert plain.config.endpoint == 'https://objectstorage.us-sanjose-1.oraclecloud.com'
    over = S3Storage.from_options({'bucket': 'media', 'endpoint': 'http://store:9000', 'region': 'eu-1'})
    assert (over.config.endpoint, over.config.region, over.config.namespace) == ('http://store:9000', 'eu-1', 'ns')

def test_from_options_refuses_unknown_options():
    with pytest.raises(HathorException, match=r"Unknown object_storage options: \['bukket'\]"):
        S3Storage.from_options({'bucket': 'media', 'bukket': 'x'})

def test_the_configured_endpoint_is_passed_to_every_call(bucket, library):
    storage = S3Storage.from_options({'bucket': 'media', 'endpoint': 'http://store:9000'}, root=library)
    storage.write_bytes('a.txt', b'x')
    storage.exists('a.txt')
    assert {call[3].endpoint for call in bucket.calls} == {'http://store:9000'}

def test_existing_is_one_listing_whatever_the_number_of_keys(storage, bucket):
    storage.write_bytes('show/a.mp3', b'12345')
    storage.write_bytes('show/b.mp3', b'1')
    bucket.objects['elsewhere/c.mp3'] = b'x'
    bucket.calls.clear()
    assert storage.existing(['show/a.mp3', 'show/gone.mp3', 'show/b.mp3']) == {'show/a.mp3': 5, 'show/b.mp3': 1}
    assert [call[0] for call in bucket.calls] == ['list_objects']
    assert storage.existing([]) == {}
    assert len(bucket.calls) == 1

def test_existing_without_a_prefix_lists_the_whole_bucket(library, bucket):
    storage = S3Storage('media', root=library)
    storage.write_bytes('a.mp3', b'12')
    assert storage.existing(['a.mp3']) == {'a.mp3': 2}
    assert bucket.calls[-1][2] == ''

def test_list_files_are_relative_to_the_library_with_their_age(storage, bucket):
    storage.write_bytes('feeds/b.xml', b'x')
    storage.write_bytes('feeds/a.xml', b'x')
    storage.write_bytes('other/c.xml', b'x')
    bucket.objects['hathor/feeds/folder/'] = b''
    listing = storage.list_files('feeds')
    assert list(listing) == ['feeds/a.xml', 'feeds/b.xml']
    assert listing['feeds/a.xml'] == bucket.modified['hathor/feeds/a.xml']
    assert storage.list_files('nothing') == {}
    assert list(storage.list_files('')) == ['feeds/a.xml', 'feeds/b.xml', 'other/c.xml']

def test_location_is_an_address(storage):
    assert storage.location('show/a.mp3') == 's3://media/hathor/show/a.mp3'

def test_bytes_are_stored_with_a_content_type_from_the_name(storage, bucket):
    storage.write_bytes('.hathor/index.json', b'{}')
    storage.write_bytes('.hathor/feeds/podcasts.opml', b'<opml/>')
    assert bucket.content_types == {'hathor/.hathor/index.json': 'application/json',
                                    'hathor/.hathor/feeds/podcasts.opml': 'text/x-opml'}


def test_object_store_operations_get_client_spans(storage, bucket, tmp_path, exporters):
    del bucket
    spans, _ = exporters
    source = tmp_path / 'a.mp3'
    source.write_bytes(b'audio')
    storage.put_file(source, 'show/a.mp3')
    storage.write_bytes('show/b.mp3', b'bb')
    storage.read_bytes('show/a.mp3')
    storage.list_files('show')
    storage.move('show/a.mp3', 'moved/a.mp3')
    storage.delete_tree('show')
    done = exported(spans, 'hathor.s3.')
    assert [(span.name, dict(span.attributes)) for span in done if span.name != 'hathor.s3.list'] == [
        ('hathor.s3.upload', {'bytes': 5}), ('hathor.s3.upload', {'bytes': 2}), ('hathor.s3.download', {'bytes': 5}),
        ('hathor.s3.move', {'bytes': 5}), ('hathor.s3.delete_tree', {'objects': 1})]
    assert {span.kind.name for span in done} == {'CLIENT'}
    assert dict([span for span in done if span.name == 'hathor.s3.list'][0].attributes) == {'objects': 2}
