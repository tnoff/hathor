'''
The database as an object in the bucket, guarded by a Kubernetes Lease

Writers here are short batch jobs (the hourly sync, a toolbox session), so the SQLite file does not need a
volume: a writer takes a Lease, downloads the file, works on the local copy and uploads it when it is done.
A Lease rather than a lock object because the Kubernetes API makes the take-over atomic (an update that
names a stale resourceVersion is refused), which a conditional write through an S3 gateway does not. A
writer that dies cannot strand it: the Lease carries a duration, and anyone may take it once that has
passed without a renewal.

A reader takes no Lease: it downloads a snapshot and never uploads.
'''
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from os import environ
from pathlib import Path
from socket import gethostname
import sqlite3
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import requests
from s3_client import ObjectStorageException, PreconditionFailed, get_file, head_object, upload_file

from hathor.exc import HathorException
from hathor.storage import OUTPUT_DIRECTORY, S3Storage

DATABASE_KEY = f'{OUTPUT_DIRECTORY}/hathor.db'
IN_CLUSTER = Path('/var/run/secrets/kubernetes.io/serviceaccount')
MICROTIME = '%Y-%m-%dT%H:%M:%S.%fZ'
OPTIONS = {'lease', 'namespace', 'ttl_seconds', 'wait_seconds'}


class LeaseHeld(HathorException):
    '''
    Another writer holds the Lease
    '''

class LeaseLost(HathorException):
    '''
    This writer's Lease was taken, or could not be renewed in time: what it did must not be uploaded
    '''


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, MICROTIME).replace(tzinfo=timezone.utc)


class Lease:  # pylint: disable=too-many-instance-attributes
    '''
    A coordination.k8s.io Lease, through the Kubernetes API with the pod's ServiceAccount token

    name          : The Lease's name
    namespace     : Where it lives, the pod's own namespace when None
    ttl_seconds   : How long it holds without a renewal. It is renewed every third of that while held
    wait_seconds  : How long acquire waits for a holder to finish before it gives up
    api_url       : The API server, from the pod's environment when None
    token_file    : The ServiceAccount token, read on every request since it rotates
    ca_file       : The CA the API server's certificate is checked against
    session       : A requests session, for tests
    '''
    def __init__(self, name: str, namespace: str | None = None, ttl_seconds: int = 600, wait_seconds: int = 300,
                 api_url: str | None = None, token_file: Path | None = None, ca_file: Path | str | bool | None = None,
                 session: requests.Session | None = None, logger=None):
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        if not name:
            raise HathorException('A lease needs a name')
        if ttl_seconds < 30:
            raise HathorException('A lease ttl under 30 seconds would expire between two renewals')
        self.name = name
        self.ttl_seconds = int(ttl_seconds)
        self.wait_seconds = wait_seconds
        self.holder = f'{gethostname()}-{uuid4().hex[:8]}'
        self.logger = logger
        self.token_file = Path(token_file) if token_file else IN_CLUSTER / 'token'
        self.ca_file = IN_CLUSTER / 'ca.crt' if ca_file is None else ca_file
        self.session = session or requests.Session()
        self.api_url = api_url or self._in_cluster_url()
        self.namespace = namespace or self._own_namespace()
        self.lost = False
        self._object = None
        self._last_renewed = None
        self._stop = Event()
        self._thread = None

    @staticmethod
    def _in_cluster_url() -> str:
        host, port = environ.get('KUBERNETES_SERVICE_HOST'), environ.get('KUBERNETES_SERVICE_PORT')
        if not host:
            raise HathorException('Not in a cluster (no KUBERNETES_SERVICE_HOST), so there is no lease to take')
        return f'https://{host}:{port or 443}'

    @staticmethod
    def _own_namespace() -> str:
        try:
            return (IN_CLUSTER / 'namespace').read_text(encoding='utf-8').strip()
        except OSError as e:
            raise HathorException('No lease namespace given and the pod has none') from e

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        headers = {}
        if self.token_file.exists():
            headers['Authorization'] = f'Bearer {self.token_file.read_text(encoding="utf-8").strip()}'
        try:
            return self.session.request(method, f'{self.api_url}{url}', headers=headers, timeout=15,
                                        verify=str(self.ca_file) if isinstance(self.ca_file, Path) else self.ca_file, **kwargs)
        except requests.RequestException as e:
            raise HathorException(f'Kubernetes API request failed: {e}') from e

    @property
    def _collection(self) -> str:
        return f'/apis/coordination.k8s.io/v1/namespaces/{self.namespace}/leases'

    def _spec(self, transitions: int, acquired: datetime | None = None) -> dict:
        now = _now()
        return {'holderIdentity': self.holder, 'leaseDurationSeconds': self.ttl_seconds,
                'acquireTime': (acquired or now).strftime(MICROTIME), 'renewTime': now.strftime(MICROTIME),
                'leaseTransitions': transitions}

    def _try_acquire(self):
        response = self._request('GET', f'{self._collection}/{self.name}')
        if response.status_code == 404:
            body = {'apiVersion': 'coordination.k8s.io/v1', 'kind': 'Lease',
                    'metadata': {'name': self.name, 'namespace': self.namespace}, 'spec': self._spec(0)}
            created = self._request('POST', self._collection, json=body)
            if created.status_code == 409:
                raise LeaseHeld(f'Lease {self.name} was just created by another writer')
            self._check(created, 'create')
            self._object = created.json()
            return
        self._check(response, 'read')
        current = response.json()
        spec = current.get('spec') or {}
        holder = spec.get('holderIdentity')
        renewed = _parse(spec.get('renewTime')) or _parse(spec.get('acquireTime'))
        duration = spec.get('leaseDurationSeconds') or self.ttl_seconds
        if holder and renewed and renewed + timedelta(seconds=duration) > _now():
            raise LeaseHeld(f'Lease {self.name} is held by {holder} until {(renewed + timedelta(seconds=duration)).isoformat()}')
        current['spec'] = self._spec((spec.get('leaseTransitions') or 0) + 1)
        taken = self._request('PUT', f'{self._collection}/{self.name}', json=current)
        if taken.status_code == 409:
            raise LeaseHeld(f'Lease {self.name} was taken by another writer first')
        self._check(taken, 'take')
        self._object = taken.json()

    @staticmethod
    def _check(response: requests.Response, action: str):
        if response.status_code >= 300:
            raise HathorException(f'Could not {action} the lease: HTTP {response.status_code} {response.text[:200]}')

    def acquire(self):
        '''
        Take the Lease, waiting up to wait_seconds for a holder to release it or let it expire, and start
        renewing it. Raises LeaseHeld when it is still held after that
        '''
        deadline = monotonic() + self.wait_seconds
        while True:
            try:
                self._try_acquire()
                break
            except LeaseHeld as e:
                if monotonic() >= deadline:
                    raise
                if self.logger:
                    self.logger.info(f'{e}; waiting')
                sleep(min(5, max(deadline - monotonic(), 0)))
        self.lost = False
        self._last_renewed = monotonic()
        self._stop.clear()
        self._thread = Thread(target=self._renew_loop, name=f'lease-{self.name}', daemon=True)
        self._thread.start()
        if self.logger:
            self.logger.info(f'Holding lease {self.namespace}/{self.name} as {self.holder}')

    def renew(self):
        '''
        Push the renewal time forward. Raises LeaseLost when somebody else holds it now
        '''
        body = self._object
        body['spec'] = {**body['spec'], 'renewTime': _now().strftime(MICROTIME)}
        response = self._request('PUT', f'{self._collection}/{self.name}', json=body)
        if response.status_code == 409:
            raise LeaseLost(f'Lease {self.name} was taken by another writer')
        self._check(response, 'renew')
        self._object = response.json()
        if self._object.get('spec', {}).get('holderIdentity') != self.holder:
            raise LeaseLost(f'Lease {self.name} is held by someone else')
        self._last_renewed = monotonic()

    def _renew_loop(self):
        while not self._stop.wait(self.ttl_seconds / 3):
            try:
                self.renew()
            except LeaseLost as e:
                self._give_up(str(e))
                return
            except HathorException as e:
                # The API server may be unreachable for a moment: keep trying until the Lease would have lapsed
                if monotonic() - self._last_renewed >= self.ttl_seconds:
                    self._give_up(f'Lease {self.name} could not be renewed for {self.ttl_seconds} seconds: {e}')
                    return
                if self.logger:
                    self.logger.warning(f'Could not renew lease {self.name}, will try again: {e}')

    def _give_up(self, why: str):
        self.lost = True
        if self.logger:
            self.logger.error(why)

    def check(self):
        '''
        Raise LeaseLost if this writer no longer holds the Lease
        '''
        if self.lost:
            raise LeaseLost(f'Lease {self.name} was lost while the database was being worked on, so nothing was uploaded')

    def release(self):
        '''
        Stop renewing and give the Lease up, so the next writer does not wait out the duration. A failure
        to release is only logged: the Lease expires on its own
        '''
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
        if self._object is None or self.lost:
            return
        try:
            body = self._object
            body['spec'] = {**body['spec'], 'holderIdentity': None}
            response = self._request('PUT', f'{self._collection}/{self.name}', json=body)
            if response.status_code >= 300 and self.logger:
                self.logger.warning(f'Could not release lease {self.name}: HTTP {response.status_code}')
        except HathorException as e:
            if self.logger:
                self.logger.warning(f'Could not release lease {self.name}: {e}')
        self._object = None


def _digest(path: Path) -> str:
    hasher = sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            hasher.update(block)
    return hasher.hexdigest()


class BucketDatabase:
    '''
    A local copy of the database file, and the Lease and bucket object it comes from and goes back to

    storage    : The S3Storage whose bucket and prefix hold .hathor/hathor.db
    directory  : Where the local copy lives (a scratch directory)
    lease      : The Lease a writer holds for the whole life of the copy. None for a reader
    '''
    def __init__(self, storage: S3Storage, directory: Path, lease: Lease | None, logger):
        self.storage = storage
        self.path = Path(directory) / 'hathor.db'
        self.lease = lease
        self.logger = logger
        self._etag = None
        self._digest = None
        self._open = False

    @classmethod
    def from_options(cls, options: dict, storage: S3Storage, directory: Path, logger, read_only: bool = False) -> 'BucketDatabase':
        '''
        Build from the `database_in_bucket` section of the config: lease (the Lease's name), and optionally
        namespace, ttl_seconds (600) and wait_seconds (300)
        '''
        unknown = set(options) - OPTIONS
        if unknown:
            raise HathorException(f'Unknown database_in_bucket options: {sorted(unknown)}')
        lease = None
        if not read_only:
            lease = Lease(options.get('lease'), namespace=options.get('namespace'), ttl_seconds=options.get('ttl_seconds', 600),
                          wait_seconds=options.get('wait_seconds', 300), logger=logger)
        return cls(storage, directory, lease, logger)

    @property
    def url(self) -> str:
        '''
        The connection string of the local copy
        '''
        return f'sqlite:///{self.path}'

    def _object(self) -> str:
        return self.storage._object(DATABASE_KEY)  # pylint: disable=protected-access

    def open(self) -> str:
        '''
        Take the Lease if this is a writer, download the database, and say how to connect to it
        '''
        if self.lease:
            self.lease.acquire()
        try:
            info = head_object(self.storage.bucket, self._object(), config=self.storage.config)
            if info is None:
                raise HathorException(f'There is no database at s3://{self.storage.bucket}/{self._object()}: '
                                      'put one there with `hathor database import <file>`')
            self.path.parent.mkdir(parents=True, exist_ok=True)
            for stale in (self.path, Path(f'{self.path}-journal')):
                stale.unlink(missing_ok=True)
            get_file(self.storage.bucket, self._object(), self.path, config=self.storage.config)
        except BaseException:
            self.abort()
            raise
        self._etag = info.etag
        self._digest = _digest(self.path)
        self._open = True
        self.logger.info(f'Opened the database from s3://{self.storage.bucket}/{self._object()} ({info.size} bytes)'
                         f'{"" if self.lease else ", read only"}')
        return self.url

    def abort(self):
        '''
        Let go without uploading anything
        '''
        self._open = False
        if self.lease:
            self.lease.release()

    def close(self):
        '''
        Upload the database if a writer changed it, then release the Lease. Raises if the Lease was lost,
        or the object changed under us, since either way the upload would overwrite somebody else's work
        '''
        if not self._open:
            return
        self._open = False
        try:
            if self.lease:
                self.lease.check()
                if _digest(self.path) == self._digest:
                    self.logger.info('The database did not change, nothing to upload')
                else:
                    try:
                        upload_file(self.storage.bucket, self.path, self._object(), config=self.storage.config, if_match=self._etag)
                    except PreconditionFailed as e:
                        raise HathorException(f'The database in the bucket changed while this run held the lease, '
                                              f'so its changes were not uploaded: {e}') from e
                    self.logger.info(f'Uploaded the database to s3://{self.storage.bucket}/{self._object()}')
        finally:
            if self.lease:
                self.lease.release()


def import_database(storage: S3Storage, lease: Lease, source: Path, replace: bool = False):
    '''
    Put a SQLite file in the bucket as the database, under the Lease. Refuses to overwrite one
    that is already there unless replace is set, and a file that does not pass SQLite's integrity check
    '''
    source = Path(source)
    try:
        with closing(sqlite3.connect(f'file:{source}?mode=ro', uri=True)) as connection:
            result = connection.execute('PRAGMA integrity_check').fetchone()
    except sqlite3.DatabaseError as e:
        result = str(e)
    if result != ('ok',):
        raise HathorException(f'{source} failed the integrity check: {result}')
    name = storage._object(DATABASE_KEY)  # pylint: disable=protected-access
    lease.acquire()
    try:
        if head_object(storage.bucket, name, config=storage.config) is not None and not replace:
            raise HathorException(f's3://{storage.bucket}/{name} already exists: --replace overwrites it')
        upload_file(storage.bucket, source, name, config=storage.config)
    finally:
        lease.release()


def export_database(storage: S3Storage, target: Path):
    '''
    Download the database from the bucket to a file, with no Lease (it is a snapshot)
    '''
    name = storage._object(DATABASE_KEY)  # pylint: disable=protected-access
    try:
        get_file(storage.bucket, name, Path(target), config=storage.config)
    except ObjectStorageException as e:
        raise HathorException(f'Could not download s3://{storage.bucket}/{name}: {e}') from e
