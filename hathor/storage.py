from abc import ABC, abstractmethod
from pathlib import Path, PurePosixPath
from shutil import move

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
