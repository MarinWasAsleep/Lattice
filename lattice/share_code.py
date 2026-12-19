"""Share one Lattice look as a single compact line of text.

A look is a v3 :class:`lattice.preset.Preset`. Sharing it through a file is fine for a
desktop, but a chat message, a forum post or a bug report needs something that survives
copy and paste without becoming a wall of JSON. The code here is deliberately boring:

* the preset is serialised as compact UTF-8 JSON (sorted keys, no spaces);
* that JSON is zlib-compressed and base64url-encoded without padding;
* the payload is prefixed with ``lattice1:`` so a pasted string announces what it is.

The module is pure Python on purpose: the CLI, the engine and any headless tool may read
a shared look without pulling a GUI toolkit. Decoding is bounded on both the encoded and
the decompressed side, so a hostile clipboard entry cannot inflate into memory.

Format: ``lattice1:<base64url(zlib.compress(compact_json, level=9))>``
"""

from __future__ import annotations

import base64
import binascii
import json
import zlib

from lattice.preset import Preset, _preset_dict, from_json

PREFIX = "lattice1:"
# A generous one-line budget: 64 KiB of base64 is already a very large look.
MAX_CODE_CHARS = 65536
# The decompressed JSON is allowed to be four times larger than the encoded budget;
# anything beyond that is a zip bomb, not a preset.
MAX_DECOMPRESSED_BYTES = 262144


def encode_preset_code(preset: Preset) -> str:
    """Return preset as a single ``lattice1:`` line, compact and padding-free.

    The JSON is the same object :func:`lattice.preset.to_json` writes, but with the
    separators of compact JSON: a shared look is meant for a single line, not for a diff.
    """
    data = _preset_dict(preset)
    payload = json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    compressed = zlib.compress(payload, level=9)
    encoded = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    code = PREFIX + encoded
    if len(code) > MAX_CODE_CHARS:
        raise ValueError(
            f"preset code is too long ({len(code)} characters, limit {MAX_CODE_CHARS})"
        )
    return code


def decode_preset_code(code: str, *, app: str | None = None) -> Preset:
    """Parse a ``lattice1:`` line back into a Preset, or raise ValueError.

    Whitespace around or inside the pasted line is ignored: a code wrapped by a mail
    client must keep working. Every malformed layer (prefix, base64, zlib, JSON, size)
    is reported as a ValueError naming the problem, never as a raw decoder exception.
    """
    if not isinstance(code, str):
        raise ValueError(f"preset code must be a string, got {type(code).__name__}")
    if len(code) > MAX_CODE_CHARS * 4:
        raise ValueError(
            f"preset code is too long ({len(code)} characters, limit {MAX_CODE_CHARS})"
        )
    text = _compact(code)
    if not text:
        raise ValueError("empty preset code")
    if not text.startswith(PREFIX):
        raise ValueError(f"not a Lattice preset code: expected the {PREFIX!r} prefix")
    if len(text) > MAX_CODE_CHARS:
        raise ValueError(
            f"preset code is too long ({len(text)} characters, limit {MAX_CODE_CHARS})"
        )
    body = text[len(PREFIX):]
    if not body:
        raise ValueError("preset code carries no payload")
    payload = _decode_base64(body)
    raw = _decompress(payload)
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"preset code is not valid UTF-8: {exc}") from exc
    try:
        return from_json(decoded, app=app)
    except RecursionError as exc:
        raise ValueError("invalid preset JSON: nesting too deep") from exc
    except ValueError as exc:
        raise ValueError(f"invalid preset data: {exc}") from exc


def is_preset_code(text: str) -> bool:
    """Return True only when text is a complete, decodable ``lattice1:`` code."""
    if not isinstance(text, str):
        return False
    if len(text) > MAX_CODE_CHARS * 4:
        return False
    candidate = _compact(text)
    if not candidate or not candidate.startswith(PREFIX):
        return False
    try:
        decode_preset_code(candidate)
    except ValueError:
        return False
    return True


def _compact(code: str) -> str:
    """Return code without spaces or line breaks, so a wrapped paste still reads."""
    return "".join(code.split())


def _decode_base64(body: str) -> bytes:
    """Decode unpadded base64url, restoring padding and rejecting invalid characters."""
    padding = (-len(body)) % 4
    try:
        return base64.b64decode(body + "=" * padding, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"preset code is not valid base64url: {exc}") from exc


def _decompress(payload: bytes) -> bytes:
    """Inflate payload with a hard output bound, refusing bombs and broken streams."""
    inflater = zlib.decompressobj()
    try:
        raw = inflater.decompress(payload, MAX_DECOMPRESSED_BYTES + 1)
        if len(raw) > MAX_DECOMPRESSED_BYTES:
            raise ValueError(
                "preset code decompresses to more than "
                f"{MAX_DECOMPRESSED_BYTES} bytes"
            )
        if inflater.unconsumed_tail:
            raise ValueError(
                "preset code decompresses to more than "
                f"{MAX_DECOMPRESSED_BYTES} bytes"
            )
        if not inflater.eof:
            raise ValueError("preset code carries a truncated or invalid zlib stream")
        if inflater.unused_data:
            raise ValueError("preset code carries trailing data after the zlib stream")
        rest = inflater.flush()
    except zlib.error as exc:
        raise ValueError(f"preset code is not valid zlib data: {exc}") from exc
    if len(raw) + len(rest) > MAX_DECOMPRESSED_BYTES:
        raise ValueError(
            "preset code decompresses to more than "
            f"{MAX_DECOMPRESSED_BYTES} bytes"
        )
    return raw + rest


__all__ = [
    "MAX_CODE_CHARS",
    "MAX_DECOMPRESSED_BYTES",
    "PREFIX",
    "decode_preset_code",
    "encode_preset_code",
    "is_preset_code",
]
