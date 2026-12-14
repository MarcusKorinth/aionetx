"""Prepare immutable send data without retaining unrelated backing storage."""

from aionetx.api.bytes_like import BytesLike


def snapshot_send_payload(data: BytesLike) -> bytes:
    """Reuse complete immutable bytes storage; snapshot every other buffer."""
    if type(data) is bytes:
        return data
    if isinstance(data, memoryview) and data.c_contiguous:
        backing = data.obj
        if type(backing) is bytes and data.nbytes == len(backing):
            return backing
    # Readonly views may wrap mutable storage. Partial views must not keep an
    # arbitrarily large backing object alive for a small queued write.
    # Subclasses retain their existing bytes() conversion semantics.
    return bytes(data)
