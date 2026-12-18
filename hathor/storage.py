from abc import ABC, abstractmethod
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from posixpath import normpath
from shutil import move
from tempfile import TemporaryDirectory

from opentelemetry.trace import SpanKind
from s3_client import (
    ObjectStorageException, OciConfig, S3Config, S3RequestError, config_from_env, delete_file, get_bytes, get_file,
    head_object, list_objects, put_bytes, upload_file,
)

from hathor.exc import HathorException
from hathor import utils
from hathor.telemetry import TRACER


class Storage(ABC):
    '''
    Where episode files and artwork live

    Everything is addressed by a key: a posix path relative to the library root, such as
    `my_podcast/2026-01-01.Episode_1.mp3`. The client keeps keys in the database and never
    touches a file any other way, so another backend (an object store) only has to
    implement this class

    A key that is not relative to the root (an absolute path) is a file somewhere else on the
    local disk, left as it was by a library that predates relative keys. Only LocalStorage
    can serve one; public_key tells such a key from one inside the root
    '''

    # True when the index, feeds and OPML are kept in the store too, because there is no shared
    # directory for a web server to read them from
    holds_outputs = False

    @abstractmethod
    def key_from_path(self, path: Path) -> str:
        '''
        Key for a path a user typed (a podcast location, a new episode file name): relative
        to the root if it is inside it, otherwise the absolute path

        path: Path to describe
        '''

    @abstractmethod
    def public_key(self, key: str) -> str | None:
        '''
        The key relative to the root, or None if it points outside of it (an old absolute
        key, or a hand edited `../x`)

        key: Any key
        '''

    @abstractmethod
    def canonical(self, key: str) -> str:
        '''
        One spelling for each location, so two keys can be compared

        key: Any key
        '''

    @abstractmethod
    def parent_key(self, key: str) -> str:
        '''
        The directory a key is in, as a key. The parent of the root is outside of it, so it
        is the absolute path

        key: Any key
        '''

    @staticmethod
    def join(directory: str, name: str) -> str:
        '''
        Key of a file in a directory key
        '''
        return str(PurePosixPath(directory) / name)

    @abstractmethod
    def ensure_directory(self, key: str):
        '''
        Make a directory exist, where that means anything for the backend
        '''

    @abstractmethod
    def staging_path(self, directory: str) -> Path | None:
        '''
        A local directory downloads for this directory key can be written in directly, so
        that storing them costs nothing, or None if there is none and the client has to
        use a scratch directory

        directory: Directory key
        '''

    @abstractmethod
    def put_file(self, source: Path, key: str):
        '''
        Store a local file under a key and remove the local file

        source: Finished file, tags and all
        key:    Where it goes
        '''

    @abstractmethod
    def write_bytes(self, key: str, data: bytes):
        '''
        Store data under a key, replacing what is there. A reader sees the old content or
        the new, never half of it
        '''

    @abstractmethod
    def read_bytes(self, key: str) -> bytes:
        '''
        Content of a key
        '''

    @abstractmethod
    def exists(self, key: str) -> bool:
        '''
        True if the key holds a file
        '''

    @abstractmethod
    def size(self, key: str) -> int:
        '''
        Size in bytes
        '''

    @abstractmethod
    def existing(self, keys: list[str]) -> dict[str, int]:
        '''
        Size of each of the keys that holds a file; the others are left out. One call for
        any number of keys, so a library is checked with one listing instead of a request each

        keys: Keys relative to the root
        '''

    @abstractmethod
    def list_files(self, prefix: str) -> dict[str, datetime]:
        '''
        Every file under a directory key, as keys relative to the root, with when each was
        last written (timezone aware). '' is the whole library

        prefix: Directory key
        '''

    @abstractmethod
    def location(self, key: str) -> str:
        '''
        Where a key is, for a log line or a summary: a path, or an s3:// address
        '''

    @abstractmethod
    def delete(self, key: str):
        '''
        Remove one file. Raises FileNotFoundError when there is none
        '''

    @abstractmethod
    def delete_tree(self, key: str):
        '''
        Remove a directory key and everything under it
        '''

    @abstractmethod
    def move(self, source: str, destination: str):
        '''
        Move one file to another key
        '''


class LocalStorage(Storage):
    '''
    Files in a directory, the podcast directory

    root: The library root. None when the client has no podcast directory, in which case
          every key is an absolute path
    '''
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else None

    def key_from_path(self, path: Path) -> str:
        resolved = Path(path).resolve()
        if self.root is not None:
            try:
                return resolved.relative_to(self.root.resolve()).as_posix()
            except ValueError:
                pass
        return str(resolved)

    def public_key(self, key: str) -> str | None:
        if self.root is None:
            return None
        path = Path(key)
        root = self.root.resolve()
        try:
            return (path if path.is_absolute() else root / path).resolve().relative_to(root).as_posix()
        except ValueError:
            return None

    def path(self, key: str) -> Path:
        '''
        The file for a key. Relative keys are under the root, an absolute one is itself

        key: Any key
        '''
        path = Path(key)
        if path.is_absolute():
            return path
        if self.root is None:
            raise HathorException(f'Relative path {key} but no podcast_directory is set to find it in')
        if self.public_key(key) is None:
            raise HathorException(f'Path {key} is outside the podcast directory')
        return self.root / path

    def canonical(self, key: str) -> str:
        return self.key_from_path(self.path(key))

    def parent_key(self, key: str) -> str:
        return self.key_from_path(self.path(key).parent)

    def ensure_directory(self, key: str):
        self.path(key).mkdir(exist_ok=True, parents=True)

    def staging_path(self, directory: str) -> Path | None:
        return self.path(directory)

    def put_file(self, source: Path, key: str):
        destination = self.path(key)
        if destination.resolve() == Path(source).resolve():
            return
        destination.parent.mkdir(exist_ok=True, parents=True)
        # Not Path.rename, which is os.rename and fails with EXDEV when the two
        # directories are on different filesystems, or merely on different mount
        # points of the same filesystem -- which is what two bind mounts of one
        # drive are inside a container. move falls back to a copy and unlink.
        move(source, destination)

    def write_bytes(self, key: str, data: bytes):
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        utils.write_bytes_atomic(path, data)

    def read_bytes(self, key: str) -> bytes:
        return self.path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self.path(key).is_file()

    def size(self, key: str) -> int:
        return self.path(key).stat().st_size

    def existing(self, keys: list[str]) -> dict[str, int]:
        found = {}
        for key in keys:
            path = self.path(key)
            if path.is_file():
                found[key] = path.stat().st_size
        return found

    def list_files(self, prefix: str) -> dict[str, datetime]:
        directory = self.path(prefix)
        if not directory.is_dir():
            return {}
        root = self.root.resolve()
        return {path.resolve().relative_to(root).as_posix(): datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                for path in sorted(directory.rglob('*')) if path.is_file()}

    def location(self, key: str) -> str:
        return str(self.path(key))

    def delete(self, key: str):
        self.path(key).unlink()

    def delete_tree(self, key: str):
        utils.rm_tree(self.path(key))

    def move(self, source: str, destination: str):
        self.put_file(self.path(source), destination)


def _s3_span(name: str, **attributes):
    '''A client span around one object-store operation; the HTTP requests under it are not traced by name'''
    return TRACER.start_as_current_span(name, kind=SpanKind.CLIENT, attributes=attributes)


class S3Storage(Storage):
    '''
    Files in a bucket of an S3-compatible store, through the s3-client package

    Keys are the same relative posix paths LocalStorage uses, under `prefix` in the bucket. A key that is
    not inside the library (an absolute path, or one that climbs out with `..`) is a file on a local
    disk, which this backend cannot serve: public_key says None for it, and anything that would store
    one raises. Nothing is staged in a directory of the store, so downloads need a scratch directory

    bucket  : Bucket name
    prefix  : Where the library starts in the bucket, "" for the top
    root    : The library directory a user's absolute path is relative to, the client's podcast_directory.
              None when there is none, in which case only relative paths can be keys
    scratch : Where a move stages the file, since a move is a download and an upload. The system temp
              directory when None
    config  : s3-client configuration (an S3Config, or an OciConfig for Oracle's native API); read from the
              environment (AWS_ACCESS_KEY_ID and the rest, or S3_BACKEND=oci and its variables) when None
    '''
    holds_outputs = True

    def __init__(self, bucket: str, prefix: str = '', root: Path | None = None,
                 scratch: Path | None = None, config: S3Config | OciConfig | None = None):
        if not bucket:
            raise HathorException('Object storage needs a bucket')
        self.bucket = bucket
        self.prefix = prefix.strip('/')
        self.root = Path(root) if root else None
        self.scratch = Path(scratch) if scratch else None
        self.config = config

    @classmethod
    def from_options(cls, options: dict, root: Path | None = None, scratch: Path | None = None) -> 'S3Storage':
        '''
        Build from the `object_storage` section of the config: bucket, prefix (optional), endpoint and
        region (optional, over AWS_ENDPOINT_URL_S3 and AWS_REGION in the environment, or over OCI_ENDPOINT_URL
        and OCI_REGION with S3_BACKEND=oci)
        '''
        unknown = set(options) - {'bucket', 'prefix', 'endpoint', 'region'}
        if unknown:
            raise HathorException(f'Unknown object_storage options: {sorted(unknown)}')
        config = config_from_env()
        overrides = {name: options[name] for name in ('endpoint', 'region') if options.get(name)}
        if overrides:
            config = replace(config, **overrides)
        return cls(options.get('bucket'), prefix=options.get('prefix') or '', root=root, scratch=scratch, config=config)

    def _object(self, key: str) -> str:
        '''
        The object name for a key
        '''
        public = self.public_key(key)
        if public is None or public == '.':
            raise HathorException(f'Key {key} is not inside the library, object storage cannot hold it')
        return f'{self.prefix}/{public}' if self.prefix else public

    def key_from_path(self, path: Path) -> str:
        path = Path(path)
        if path.is_absolute() and self.root is not None:
            try:
                return path.resolve().relative_to(self.root.resolve()).as_posix()
            except ValueError:
                pass
        if path.is_absolute():
            return str(path)
        return self.public_key(path.as_posix()) or path.as_posix()

    def public_key(self, key: str) -> str | None:
        if PurePosixPath(key).is_absolute():
            return None
        normal = normpath(key)
        if normal == '..' or normal.startswith('../'):
            return None
        return normal

    def canonical(self, key: str) -> str:
        return self.public_key(key) or key

    def parent_key(self, key: str) -> str:
        return str(PurePosixPath(self.canonical(key)).parent)

    def ensure_directory(self, key: str):
        '''
        Nothing to make: a bucket has no directories
        '''

    def staging_path(self, directory: str) -> Path | None:
        return None

    def put_file(self, source: Path, key: str):
        with _s3_span('hathor.s3.upload', bytes=Path(source).stat().st_size):
            upload_file(self.bucket, Path(source), self._object(key), config=self.config)
        Path(source).unlink()

    def write_bytes(self, key: str, data: bytes):
        with _s3_span('hathor.s3.upload', bytes=len(data)):
            put_bytes(self.bucket, self._object(key), data, config=self.config,
                      content_type=utils.guess_content_type(PurePosixPath(key).name))

    def read_bytes(self, key: str) -> bytes:
        try:
            with _s3_span('hathor.s3.download') as span:
                data = get_bytes(self.bucket, self._object(key), config=self.config)
                span.set_attribute('bytes', len(data))
                return data
        except ObjectStorageException as error:
            # The client wraps the request error, which is where the status is
            cause = error.__cause__
            if isinstance(cause, S3RequestError) and cause.status == 404:
                raise FileNotFoundError(key) from error
            raise

    def exists(self, key: str) -> bool:
        public = self.public_key(key)
        if public is None:
            return False
        return head_object(self.bucket, self._object(public), config=self.config) is not None

    def size(self, key: str) -> int:
        info = head_object(self.bucket, self._object(key), config=self.config)
        if info is None:
            raise FileNotFoundError(key)
        return info.size

    def _listing(self, directory: str = '') -> dict[str, dict]:
        '''
        Every object under a directory key (the whole library for ''), by key: its size and last_modified
        '''
        base = f'{self.prefix}/' if self.prefix else ''
        prefix = f'{self._object(directory)}/' if directory else base
        with _s3_span('hathor.s3.list') as span:
            found = {item['key'][len(base):]: item for item in list_objects(self.bucket, prefix, config=self.config)
                     if not item['key'].endswith('/')}
            span.set_attribute('objects', len(found))
            return found

    def existing(self, keys: list[str]) -> dict[str, int]:
        if not keys:
            return {}
        found = self._listing()
        return {key: found[key]['size'] for key in keys if key in found}

    def list_files(self, prefix: str) -> dict[str, datetime]:
        return {key: item['last_modified'] for key, item in sorted(self._listing(prefix).items())}

    def location(self, key: str) -> str:
        return f's3://{self.bucket}/{self._object(key)}'

    def delete(self, key: str):
        # Checked first: a store may answer a delete of a missing object with success
        if not self.exists(key):
            raise FileNotFoundError(key)
        delete_file(self.bucket, self._object(key), config=self.config)

    def delete_tree(self, key: str):
        with _s3_span('hathor.s3.delete_tree') as span:
            deleted = 0
            for item in list_objects(self.bucket, f'{self._object(key)}/', config=self.config):
                delete_file(self.bucket, item['key'], config=self.config)
                deleted += 1
            span.set_attribute('objects', deleted)

    def move(self, source: str, destination: str):
        # No rename in S3, and the client has no server side copy: download, upload, then delete
        source_object, destination_object = self._object(source), self._object(destination)
        if source_object == destination_object:
            return
        if head_object(self.bucket, source_object, config=self.config) is None:
            raise FileNotFoundError(source)
        if self.scratch is not None:
            self.scratch.mkdir(parents=True, exist_ok=True)
        with _s3_span('hathor.s3.move') as span:
            with TemporaryDirectory(dir=self.scratch) as staging:
                staged = Path(staging) / PurePosixPath(source_object).name
                get_file(self.bucket, source_object, staged, config=self.config)
                span.set_attribute('bytes', staged.stat().st_size)
                upload_file(self.bucket, staged, destination_object, config=self.config)
            delete_file(self.bucket, source_object, config=self.config)


OUTPUT_DIRECTORY = '.hathor'

class Outputs(ABC):
    '''
    Where `episode_index` puts the index, the rss feeds and the opml, which are for a web server
    to hand out rather than for hathor to read back. Feed files are named, never addressed by
    path: a name is the file name under the feeds directory, such as `my_podcast.xml`
    '''

    @property
    @abstractmethod
    def index_location(self) -> str | None:
        '''
        Where the index is written, None when nothing says
        '''

    @abstractmethod
    def write_index(self, data: bytes):
        '''
        Write the index, replacing the last one in one piece
        '''

    @abstractmethod
    def feed_files(self) -> list[str]:
        '''
        Names of the files under the feeds directory
        '''

    @abstractmethod
    def has_feed_file(self, name: str) -> bool:
        '''
        True if the feeds directory holds the name
        '''

    @abstractmethod
    def write_feed_file(self, name: str, data: bytes):
        '''
        Write a feed, the opml or an image, replacing the last one in one piece
        '''

    @abstractmethod
    def delete_feed_file(self, name: str):
        '''
        Remove a name from the feeds directory
        '''


class LocalOutputs(Outputs):
    '''
    Files in two directories a web server shares with hathor

    index_file      : Where the index goes, None when it is not wanted
    feeds_directory : Where feeds go
    '''
    def __init__(self, index_file: Path | None = None, feeds_directory: Path | None = None):
        self.index_file = Path(index_file) if index_file else None
        self.feeds_directory = Path(feeds_directory) if feeds_directory else None

    @property
    def index_location(self) -> str | None:
        return str(self.index_file) if self.index_file else None

    def write_index(self, data: bytes):
        utils.write_bytes_atomic(self.index_file, data)

    def feed_files(self) -> list[str]:
        if not self.feeds_directory.is_dir():
            return []
        return sorted(path.name for path in self.feeds_directory.iterdir() if path.is_file())

    def has_feed_file(self, name: str) -> bool:
        return (self.feeds_directory / name).is_file()

    def write_feed_file(self, name: str, data: bytes):
        self.feeds_directory.mkdir(parents=True, exist_ok=True)
        utils.write_bytes_atomic(self.feeds_directory / name, data)

    def delete_feed_file(self, name: str):
        (self.feeds_directory / name).unlink()


class StoredOutputs(Outputs):
    '''
    Objects in the same store as the library, under `.hathor/`: the index at `.hathor/index.json` and
    the feeds, opml and images in `.hathor/feeds/`. A dot directory, like the artwork's, so it can
    never be a podcast's. Whatever serves the library serves `/feeds/` from there

    storage: A Storage whose holds_outputs is True
    '''
    def __init__(self, storage: Storage):
        self.storage = storage
        self.index_key = f'{OUTPUT_DIRECTORY}/index.json'
        self.feeds_key = f'{OUTPUT_DIRECTORY}/feeds'

    @property
    def index_location(self) -> str:
        return self.storage.location(self.index_key)

    def write_index(self, data: bytes):
        self.storage.write_bytes(self.index_key, data)

    def feed_files(self) -> list[str]:
        return [PurePosixPath(key).name for key in self.storage.list_files(self.feeds_key)]

    def has_feed_file(self, name: str) -> bool:
        return self.storage.exists(self.storage.join(self.feeds_key, name))

    def write_feed_file(self, name: str, data: bytes):
        self.storage.write_bytes(self.storage.join(self.feeds_key, name), data)

    def delete_feed_file(self, name: str):
        self.storage.delete(self.storage.join(self.feeds_key, name))
