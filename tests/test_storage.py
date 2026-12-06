
from datetime import datetime, timezone

import pytest

from hathor.exc import HathorException
from hathor.storage import LocalOutputs, LocalStorage

@pytest.fixture(name='root')
def root_fixture(tmp_path):
    root = tmp_path / 'library'
    root.mkdir()
    return root

@pytest.fixture(name='storage')
def storage_fixture(root):
    return LocalStorage(root)

def test_a_path_inside_the_root_is_a_relative_key(storage, root):
    assert storage.key_from_path(root / 'show' / 'a.mp3') == 'show/a.mp3'
    assert storage.key_from_path(root) == '.'

def test_a_path_outside_the_root_stays_absolute(storage, tmp_path):
    assert storage.key_from_path(tmp_path / 'elsewhere' / 'a.mp3') == str((tmp_path / 'elsewhere' / 'a.mp3').resolve())

def test_a_symlinked_root_is_seen_through(root, tmp_path):
    link = tmp_path / 'link'
    link.symlink_to(root)
    assert LocalStorage(link).key_from_path(root / 'a.mp3') == 'a.mp3'

def test_without_a_root_every_key_is_absolute(tmp_path):
    storage = LocalStorage()
    assert storage.key_from_path(tmp_path / 'a.mp3') == str((tmp_path / 'a.mp3').resolve())
    assert storage.public_key(str(tmp_path / 'a.mp3')) is None
    with pytest.raises(HathorException, match='no podcast_directory'):
        storage.path('show/a.mp3')

def test_public_key_is_only_for_files_under_the_root(storage, root, tmp_path):
    assert storage.public_key('show/a.mp3') == 'show/a.mp3'
    assert storage.public_key(str(root / 'show' / 'a.mp3')) == 'show/a.mp3'
    assert storage.public_key(str(tmp_path / 'a.mp3')) is None
    assert storage.public_key('../a.mp3') is None

def test_a_key_that_escapes_the_root_is_refused(storage):
    with pytest.raises(HathorException, match='outside the podcast directory'):
        storage.path('../a.mp3')

def test_an_absolute_key_is_the_file_itself(storage, tmp_path):
    assert storage.path(str(tmp_path / 'a.mp3')) == tmp_path / 'a.mp3'

def test_canonical_gives_one_spelling(storage, root):
    assert storage.canonical(str(root / 'show')) == storage.canonical('show') == 'show'

def test_join_and_parent_key(storage, root, tmp_path):
    assert storage.join('show', 'a.mp3') == 'show/a.mp3'
    assert storage.join('.', 'a.mp3') == 'a.mp3'
    assert storage.parent_key('show/a.mp3') == 'show'
    assert storage.parent_key('show') == '.'
    # the parent of the root itself is outside it
    assert storage.parent_key('.') == str(root.parent.resolve())
    assert storage.parent_key(str(tmp_path / 'x' / 'a.mp3')) == str((tmp_path / 'x').resolve())

def test_ensure_directory_makes_parents(storage, root):
    storage.ensure_directory('a/b')
    assert (root / 'a' / 'b').is_dir()
    assert storage.staging_path('a/b') == root / 'a' / 'b'

def test_write_read_exists_size_delete(storage, root):
    assert not storage.exists('show/a.bin')
    storage.write_bytes('show/a.bin', b'12345')
    assert (root / 'show' / 'a.bin').read_bytes() == b'12345'
    assert storage.read_bytes('show/a.bin') == b'12345'
    assert storage.exists('show/a.bin')
    assert storage.size('show/a.bin') == 5
    storage.write_bytes('show/a.bin', b'12')
    assert storage.size('show/a.bin') == 2
    storage.delete('show/a.bin')
    assert not storage.exists('show/a.bin')
    with pytest.raises(FileNotFoundError):
        storage.delete('show/a.bin')

def test_exists_is_false_for_a_directory(storage):
    storage.ensure_directory('show')
    assert not storage.exists('show')

def test_put_file_moves_the_file_in(storage, root, tmp_path):
    source = tmp_path / 'scratch.mp3'
    source.write_bytes(b'abc')
    storage.put_file(source, 'show/a.mp3')
    assert not source.exists()
    assert (root / 'show' / 'a.mp3').read_bytes() == b'abc'

def test_put_file_leaves_a_file_that_is_already_there(storage, root):
    (root / 'show').mkdir()
    path = root / 'show' / 'a.mp3'
    path.write_bytes(b'abc')
    storage.put_file(path, 'show/a.mp3')
    assert path.read_bytes() == b'abc'

def test_move_and_delete_tree(storage, root):
    storage.write_bytes('one/a.mp3', b'abc')
    storage.move('one/a.mp3', 'two/b.mp3')
    assert not storage.exists('one/a.mp3')
    assert storage.read_bytes('two/b.mp3') == b'abc'
    storage.delete_tree('two')
    assert not (root / 'two').exists()

def test_existing_answers_for_many_keys_at_once(storage):
    storage.write_bytes('show/a.mp3', b'12345')
    storage.write_bytes('show/b.mp3', b'1')
    assert storage.existing(['show/a.mp3', 'show/missing.mp3', 'show']) == {'show/a.mp3': 5}
    assert storage.existing([]) == {}

def test_list_files_and_location(storage, root):
    storage.write_bytes('feeds/b.xml', b'x')
    storage.write_bytes('feeds/sub/a.xml', b'x')
    storage.write_bytes('other/c.xml', b'x')
    listing = storage.list_files('feeds')
    assert list(listing) == ['feeds/b.xml', 'feeds/sub/a.xml']
    assert all(modified.tzinfo is not None and abs((datetime.now(timezone.utc) - modified).total_seconds()) < 60 for modified in listing.values())
    assert storage.list_files('nothing') == {}
    assert list(storage.list_files('')) == ['feeds/b.xml', 'feeds/sub/a.xml', 'other/c.xml']
    assert storage.location('feeds/b.xml') == str(root / 'feeds' / 'b.xml')

def test_local_outputs_write_into_the_two_directories(tmp_path):
    outputs = LocalOutputs(tmp_path / 'index.json', tmp_path / 'feeds')
    assert outputs.index_location == str(tmp_path / 'index.json')
    assert outputs.feed_files() == []
    outputs.write_index(b'{}')
    outputs.write_feed_file('a.xml', b'<rss/>')
    assert (tmp_path / 'index.json').read_bytes() == b'{}'
    assert outputs.feed_files() == ['a.xml']
    assert outputs.has_feed_file('a.xml') and not outputs.has_feed_file('b.xml')
    outputs.delete_feed_file('a.xml')
    assert outputs.feed_files() == []

def test_local_outputs_without_an_index_file_say_so():
    assert LocalOutputs().index_location is None
