"""Bounded reads of `multipart/form-data` uploads (SEC-06, issue #289).

The 5 MB limits belong to each router (SPEC-21 evidence, SPEC-23 attachments,
SPEC-24 screenshots); this helper makes sure the limit is applied **before**
the file is materialized in memory:

- Starlette reports the part size in `UploadFile.size`, so an oversized file is
  rejected without reading a single byte;
- when the size is unknown, the file is read in chunks and the read aborts as
  soon as the limit is crossed, so memory never grows past `max_bytes`.

The routers translate `UploadTooLargeError` into their own contract code
(`EVIDENCIA_INVALIDA` / `ADJUNTO_INVALIDO`); no business rule lives here.
"""
from fastapi import UploadFile

READ_CHUNK_BYTES = 64 * 1024


class UploadTooLargeError(Exception):
    """The upload exceeds the limit of its router; the file is never fully read."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(f"El archivo supera el máximo de {max_bytes} bytes")
        self.max_bytes = max_bytes


async def read_upload_limited(
    upload: UploadFile, *, max_bytes: int, chunk_size: int = READ_CHUNK_BYTES
) -> bytes:
    """File content, never holding more than `max_bytes` in memory.

    `chunk_size` must be positive; `max_bytes` is inclusive (a file of exactly
    `max_bytes` is accepted, one byte more is rejected).
    """
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > max_bytes:
        raise UploadTooLargeError(max_bytes)
    buffer = bytearray()
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        if len(buffer) + len(chunk) > max_bytes:
            raise UploadTooLargeError(max_bytes)
        buffer.extend(chunk)
    return bytes(buffer)
