"""Bounded upload reads: the 5 MB limit is applied before materializing (SEC-06)."""
import anyio
import pytest

from src.shared.infrastructure.http.uploads import (
    READ_CHUNK_BYTES,
    UploadTooLargeError,
    read_upload_limited,
)

MAX_BYTES = 5 * 1024 * 1024


class RecordingUpload:
    """Minimal `UploadFile` stand-in that records how many bytes were read."""

    def __init__(self, data: bytes, *, size: int | None = None):
        self._data = data
        self._offset = 0
        self.size = size
        self.reads = 0
        self.max_chunk_requested = 0

    async def read(self, size: int = -1) -> bytes:
        self.reads += 1
        self.max_chunk_requested = max(self.max_chunk_requested, size)
        if size < 0:
            chunk = self._data[self._offset :]
        else:
            chunk = self._data[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


def _read(upload, *, max_bytes: int, chunk_size: int = READ_CHUNK_BYTES) -> bytes:
    return anyio.run(
        lambda: read_upload_limited(upload, max_bytes=max_bytes, chunk_size=chunk_size)
    )


def test_file_up_to_the_limit_is_returned_whole():
    data = b"png" * 100

    assert _read(RecordingUpload(data), max_bytes=MAX_BYTES) == data


def test_file_of_exactly_the_limit_is_accepted():
    data = b"x" * 1024

    assert _read(RecordingUpload(data, size=1024), max_bytes=1024) == data


def test_declared_size_over_the_limit_is_rejected_without_reading():
    upload = RecordingUpload(b"x" * 1024, size=MAX_BYTES + 1)

    with pytest.raises(UploadTooLargeError) as exc:
        _read(upload, max_bytes=MAX_BYTES)

    assert exc.value.max_bytes == MAX_BYTES
    assert upload.reads == 0


def test_unknown_size_aborts_as_soon_as_the_limit_is_crossed():
    # 20 MB stream with no declared size: only a bounded prefix may be read.
    total = 20 * 1024 * 1024
    upload = RecordingUpload(b"x" * total)

    with pytest.raises(UploadTooLargeError):
        _read(upload, max_bytes=MAX_BYTES)

    # At most the limit plus one chunk; never the whole 20 MB.
    assert upload._offset <= MAX_BYTES + READ_CHUNK_BYTES
    assert upload._offset < total
    assert upload.max_chunk_requested == READ_CHUNK_BYTES


def test_small_max_bytes_uses_the_configured_chunk_size():
    upload = RecordingUpload(b"x" * 500)

    with pytest.raises(UploadTooLargeError):
        _read(upload, max_bytes=100, chunk_size=64)

    assert upload._offset == 128


def test_non_positive_chunk_size_is_a_programming_error():
    with pytest.raises(ValueError):
        _read(RecordingUpload(b"x"), max_bytes=10, chunk_size=0)
