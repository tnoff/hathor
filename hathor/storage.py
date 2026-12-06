from abc import ABC, abstractmethod
from dataclasses import replace
from pathlib import Path, PurePosixPath
from posixpath import normpath
from shutil import move
from tempfile import TemporaryDirectory

from s3_client import (
    ObjectStorageException, S3Config, S3RequestError, config_from_env, delete_file, get_bytes, get_file, head_object,
    list_objects, put_bytes, upload_file,
)

from hathor.exc import HathorException
from hathor import utils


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

    def delete(self, key: str):
        self.path(key).unlink()

    def delete_tree(self, key: str):
        utils.rm_tree(self.path(key))

    def move(self, source: str, destination: str):
        self.put_file(self.path(source), destination)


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
    config  : s3-client configuration; read from the environment (AWS_ACCESS_KEY_ID and the rest) when None
    '''
    def __init__(self, bucket: str, prefix: str = '', root: Path | None = None,
                 scratch: Path | None = None, config: S3Config | None = None):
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
        region (optional, over AWS_ENDPOINT_URL_S3 and AWS_REGION in the environment)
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
        upload_file(self.bucket, Path(source), self._object(key), config=self.config)
        Path(source).unlink()

    def write_bytes(self, key: str, data: bytes):
        put_bytes(self.bucket, self._object(key), data, config=self.config)

    def read_bytes(self, key: str) -> bytes:
        try:
            return get_bytes(self.bucket, self._object(key), config=self.config)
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

    def delete(self, key: str):
        # Checked first: a store may answer a delete of a missing object with success
        if not self.exists(key):
            raise FileNotFoundError(key)
        delete_file(self.bucket, self._object(key), config=self.config)

    def delete_tree(self, key: str):
        for item in list_objects(self.bucket, f'{self._object(key)}/', config=self.config):
            delete_file(self.bucket, item['key'], config=self.config)

    def move(self, source: str, destination: str):
        # No rename in S3, and the client has no server side copy: download, upload, then delete
        source_object, destination_object = self._object(source), self._object(destination)
        if source_object == destination_object:
            return
        if head_object(self.bucket, source_object, config=self.config) is None:
            raise FileNotFoundError(source)
        if self.scratch is not None:
            self.scratch.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.scratch) as staging:
            staged = Path(staging) / PurePosixPath(source_object).name
            get_file(self.bucket, source_object, staged, config=self.config)
            upload_file(self.bucket, staged, destination_object, config=self.config)
        delete_file(self.bucket, source_object, config=self.config)
