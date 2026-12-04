'''
Estimate how much disk a download needs and compare it with the free space, so an
episode that cannot fit is deferred instead of filling the disk halfway through
'''
import shutil
from logging import Logger
from pathlib import Path

from hathor.exc import InsufficientSpace

# yt-dlp's tbr is in kbit/s: bytes per second = tbr * 1000 / 8
TBR_BYTES_PER_SECOND = 1000 / 8
# yt-dlp keeps each stream it downloads and the merged output on disk at once, so a
# merge of separate video and audio peaks at about twice the final file
MERGE_PEAK_FACTOR = 2
MIB = 1024 * 1024

def free_bytes(path: Path | str) -> int:
    '''
    Free bytes on the filesystem a path is (or would be) on. The directory may not
    exist yet, so this asks the closest ancestor that does
    '''
    path = Path(path).absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free

def ensure_fits(needed: int | None, directory: Path | str, logger: Logger | None = None):
    '''
    Raise InsufficientSpace if `needed` bytes will not fit in the free space of directory
    needed      : Bytes the download will take at its peak, None if not known (then it is allowed)
    directory   : Where the download is written
    logger      : Logs the check at debug when given
    '''
    if needed is None:
        return
    available = free_bytes(directory)
    if logger:
        logger.debug(f'Download needs about {needed} bytes, {available} free in {directory}')
    if needed > available:
        raise InsufficientSpace(f'Episode needs about {needed // MIB} MiB but only {available // MIB} MiB are free in {directory}')

def _format_bytes(stream: dict, duration: float | None) -> int | None:
    '''
    Size of one stream: the exact size, then the extractor's own estimate, then bitrate times duration
    (the fallback for HLS and DASH, which report no size)
    '''
    size = stream.get('filesize') or stream.get('filesize_approx')
    if size:
        return int(size)
    bitrate = stream.get('tbr')
    duration = stream.get('duration') or duration
    if bitrate and duration:
        return int(bitrate * TBR_BYTES_PER_SECOND * duration)
    return None

def estimate_ytdlp_peak(info: dict) -> int | None:
    '''
    Peak disk use of a yt-dlp download, from the info of an extract_info(download=False)
    call, or None if any stream has no size to go on (a partial sum would only under-count)
    '''
    streams = info.get('requested_formats') or [info]
    duration = info.get('duration')
    sizes = [_format_bytes(stream, duration) for stream in streams]
    if not sizes or None in sizes:
        return None
    total = sum(sizes)
    return total * MERGE_PEAK_FACTOR if len(streams) > 1 else total

def ytdlp_download_checked(yt, download_url: str, directory: Path | str, logger: Logger) -> dict:
    '''
    Download with an open YoutubeDL, but look at the size first: resolve the formats without
    downloading, defer with InsufficientSpace if the peak will not fit, then download what was
    resolved. Logs the estimate next to the final size, to size scratch space from
    yt            : YoutubeDL instance
    download_url  : URL to download
    directory     : Where the file is written
    logger        : Logger for the estimate
    '''
    info = yt.extract_info(download_url, download=False)
    estimate = estimate_ytdlp_peak(info)
    ensure_fits(estimate, directory, logger)
    data = yt.process_ie_result(info, download=True)
    path = Path(data['requested_downloads'][0]['filepath'])
    logger.info(f'Downloaded {path.stat().st_size} bytes, estimated peak was {estimate if estimate is not None else "unknown"} bytes')
    return data
