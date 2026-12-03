"""Bounded hostile tar inspection only; never extraction or remote-file proof.

Tar cannot prove original nlink=1 or a race-free guest view. A separate trusted
frozen descriptor collector must supply that evidence; this cannot replace it.
"""
import io
import tarfile


def inspect_archive(data: bytes) -> dict:
    if (type(data) is not bytes or not 1536 <= len(data) <= 8 * 1024 * 1024
            or data[156:157] not in (b"0", b"\0")):
        raise ValueError("archive rejected")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            # Exact single synthetic allowlist; reject pax, links, dirs and duplicates.
            member = archive.next()
            if (member is None or member.name != "result.json" or not member.isfile()
                    or member.linkname or member.pax_headers or member.size > 2 * 1024 * 1024):
                raise ValueError("archive rejected")
            payload_end = 512 + ((member.size + 511) // 512) * 512
            if len(data) < payload_end + 1024 or any(data[payload_end:]):
                raise ValueError("archive rejected")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("archive rejected")
            content = stream.read(2 * 1024 * 1024 + 1)
            if len(content) != member.size or archive.next() is not None:
                raise ValueError("archive rejected")
    except (tarfile.TarError, OSError) as exc:
        raise ValueError("archive rejected") from exc
    import hashlib
    return {"sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content),
            "remote_regular_file_proven": False, "qualified": False}
