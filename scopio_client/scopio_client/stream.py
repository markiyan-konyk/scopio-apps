"""MJPEG stream -> JPEG frames, split on the JPEG markers, not the multipart framing."""

import requests

from .errors import ScopioError

SOI = b"\xff\xd8"   # start of image
EOI = b"\xff\xd9"   # end of image


def iter_jpegs(response, chunk_size=16384, max_buffer=8 * 1024 * 1024):
    """Yield JPEG frames from a streamed response; closes it when iteration stops.

    A dying stream raises ScopioError, never a raw requests error: callers reconnect on ScopioError.
    """
    buf = b""
    try:
        for chunk in _chunks(response, chunk_size):
            if not chunk:
                continue
            buf += chunk
            while True:
                start = buf.find(SOI)
                if start < 0:
                    buf = b""
                    break
                end = buf.find(EOI, start + 2)
                if end < 0:
                    if start > 0:
                        buf = buf[start:]
                    break
                yield buf[start:end + 2]
                buf = buf[end + 2:]
            if len(buf) > max_buffer:   # corrupt stream guard
                buf = b""
    finally:
        response.close()


def _chunks(response, chunk_size):
    try:
        yield from response.iter_content(chunk_size=chunk_size)
    except requests.RequestException as exc:
        raise ScopioError(f"camera stream stopped: {exc}") from exc
