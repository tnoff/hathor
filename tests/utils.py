from contextlib import contextmanager
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile
import os
import random
import string

FIXTURES_DIR = Path(__file__).parent / 'fixtures'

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
