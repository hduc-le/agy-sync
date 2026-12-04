"""Pure-Python protobuf wire format parser, serializer, and recursive rewriter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from agy_sync.sqlite_io import atomic_write_bytes

WIRE_VARINT = 0
WIRE_64BIT = 1
WIRE_LEN = 2
WIRE_32BIT = 5

VALID_WIRE_TYPES = frozenset({WIRE_VARINT, WIRE_64BIT, WIRE_LEN, WIRE_32BIT})
MAX_FIELD_NUMBER = (1 << 29) - 1
MAX_VARINT_BYTES = 10
MAX_UINT64 = (1 << 64) - 1


class ProtobufDecodeError(ValueError):
    """Raised when a byte buffer is not a valid protobuf wire stream."""


@dataclass(frozen=True)
class WireField:
    """A single decoded protobuf wire field."""

    field_number: int
    wire_type: int
    value: int | bytes


def encode_varint(value: int) -> bytes:
    """Encode an integer as a protobuf base-128 varint."""
    if value < 0:
        if value < -(1 << 63):
            raise ValueError(f"Varint value out of signed 64-bit range: {value}")
        value &= MAX_UINT64
    elif value > MAX_UINT64:
        raise ValueError(f"Varint value out of unsigned 64-bit range: {value}")

    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def decode_varint(data: bytes, offset: int = 0) -> tuple[int, int]:
    """Decode a base-128 varint starting at offset. Returns (value, next_offset)."""
    length = len(data)
    if offset >= length:
        raise ProtobufDecodeError("Unexpected end of buffer while reading varint")

    result = 0
    shift = 0
    pos = offset
    for _ in range(MAX_VARINT_BYTES):
        if pos >= length:
            raise ProtobufDecodeError("Truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7

    raise ProtobufDecodeError("Varint exceeds 10 bytes")


def parse_fields(data: bytes) -> list[WireField]:
    """Parse a complete protobuf wire message into ordered WireField entries."""
    fields: list[WireField] = []
    offset = 0
    length = len(data)

    while offset < length:
        tag, offset = decode_varint(data, offset)
        field_number = tag >> 3
        wire_type = tag & 0x07

        if field_number < 1 or field_number > MAX_FIELD_NUMBER:
            raise ProtobufDecodeError(f"Invalid field number: {field_number}")
        if wire_type not in VALID_WIRE_TYPES:
            raise ProtobufDecodeError(f"Unsupported or invalid wire type: {wire_type}")

        if wire_type == WIRE_VARINT:
            value, offset = decode_varint(data, offset)
            fields.append(WireField(field_number, wire_type, value))
        elif wire_type == WIRE_64BIT:
            end = offset + 8
            if end > length:
                raise ProtobufDecodeError("Truncated 64-bit field")
            fields.append(WireField(field_number, wire_type, data[offset:end]))
            offset = end
        elif wire_type == WIRE_LEN:
            size, offset = decode_varint(data, offset)
            end = offset + size
            if end > length:
                raise ProtobufDecodeError("Truncated length-delimited field")
            fields.append(WireField(field_number, wire_type, data[offset:end]))
            offset = end
        elif wire_type == WIRE_32BIT:
            end = offset + 4
            if end > length:
                raise ProtobufDecodeError("Truncated 32-bit field")
            fields.append(WireField(field_number, wire_type, data[offset:end]))
            offset = end

    return fields


def encode_field(field: WireField) -> bytes:
    """Serialize a single WireField back to protobuf wire bytes."""
    if field.field_number < 1 or field.field_number > MAX_FIELD_NUMBER:
        raise ValueError(f"Invalid field number: {field.field_number}")

    tag = (field.field_number << 3) | field.wire_type
    prefix = encode_varint(tag)

    if field.wire_type == WIRE_VARINT:
        if not isinstance(field.value, int):
            raise TypeError("WIRE_VARINT field value must be int")
        return prefix + encode_varint(field.value)

    if not isinstance(field.value, bytes):
        raise TypeError("Non-varint field value must be bytes")

    if field.wire_type == WIRE_64BIT:
        if len(field.value) != 8:
            raise ValueError(f"WIRE_64BIT value must be 8 bytes, got {len(field.value)}")
        return prefix + field.value

    if field.wire_type == WIRE_32BIT:
        if len(field.value) != 4:
            raise ValueError(f"WIRE_32BIT value must be 4 bytes, got {len(field.value)}")
        return prefix + field.value

    if field.wire_type == WIRE_LEN:
        return prefix + encode_varint(len(field.value)) + field.value

    raise ValueError(f"Unsupported wire type: {field.wire_type}")


def encode_fields(fields: Sequence[WireField]) -> bytes:
    """Serialize an ordered sequence of WireFields to protobuf wire bytes."""
    return b"".join(encode_field(f) for f in fields)


def get_field(fields: Sequence[WireField], field_number: int) -> WireField | None:
    """Return the last field with the given field number, matching protobuf semantics."""
    match: WireField | None = None
    for f in fields:
        if f.field_number == field_number:
            match = f
    return match


def get_fields(fields: Sequence[WireField], field_number: int) -> list[WireField]:
    """Return all fields with the given field number in wire order."""
    return [f for f in fields if f.field_number == field_number]


def set_field(
    fields: Sequence[WireField],
    field_number: int,
    wire_type: int,
    value: int | bytes,
) -> list[WireField]:
    """Replace all occurrences of field_number with a single new WireField (or append)."""
    replacement = WireField(field_number, wire_type, value)
    out: list[WireField] = []
    replaced = False
    for f in fields:
        if f.field_number == field_number:
            if not replaced:
                out.append(replacement)
                replaced = True
        else:
            out.append(f)
    if not replaced:
        out.append(replacement)
    return out


def remove_field(fields: Sequence[WireField], field_number: int) -> list[WireField]:
    """Return a copy of fields without any entries matching field_number."""
    return [f for f in fields if f.field_number != field_number]


def _is_printable_utf8(data: bytes) -> bool:
    """Return True if data decodes as UTF-8 with no binary control bytes."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    for ch in text:
        code = ord(ch)
        if code < 0x20 and ch not in ("\t", "\n", "\r"):
            return False
        if code == 0x7F:
            return False
    return True


def _contains_any(data: bytes, needles: Sequence[bytes]) -> bool:
    return any(needle in data for needle in needles)


def _apply_raw_replacements(
    data: bytes,
    ordered_pairs: Sequence[tuple[bytes, bytes]],
) -> tuple[bytes, int]:
    """Apply byte replacements in deterministic order, returning (new_bytes, count)."""
    result = data
    total = 0
    for old, new in ordered_pairs:
        if old in result:
            count = result.count(old)
            result = result.replace(old, new)
            total += count
    return result, total


def _is_plausible_submessage(
    payload: bytes,
    parsed: list[WireField],
    needles: Sequence[bytes],
) -> bool:
    """Distinguish a genuine nested protobuf message from printable text that happens to parse."""
    if not parsed:
        return False
    if not _is_printable_utf8(payload):
        return True
    has_target_in_len_field = any(
        f.wire_type == WIRE_LEN and isinstance(f.value, bytes) and _contains_any(f.value, needles)
        for f in parsed
    )
    if not has_target_in_len_field:
        return False
    return all(1 <= f.field_number <= 10000 for f in parsed)


def _rewrite_message(
    data: bytes,
    ordered_pairs: Sequence[tuple[bytes, bytes]],
    needles: Sequence[bytes],
    max_depth: int,
) -> tuple[bytes, int]:
    if not data or not _contains_any(data, needles):
        return data, 0

    fields = parse_fields(data)
    new_fields: list[WireField] = []
    total_replacements = 0

    for f in fields:
        if f.wire_type != WIRE_LEN or not isinstance(f.value, bytes):
            new_fields.append(f)
            continue

        payload = f.value
        if not _contains_any(payload, needles):
            new_fields.append(f)
            continue

        rewritten_payload: bytes | None = None
        sub_count = 0

        if max_depth > 0:
            try:
                sub_fields = parse_fields(payload)
            except ProtobufDecodeError:
                sub_fields = None

            if sub_fields is not None and _is_plausible_submessage(payload, sub_fields, needles):
                rewritten_payload, sub_count = _rewrite_message(
                    payload,
                    ordered_pairs,
                    needles,
                    max_depth - 1,
                )

        if rewritten_payload is None:
            rewritten_payload, sub_count = _apply_raw_replacements(payload, ordered_pairs)

        total_replacements += sub_count
        new_fields.append(WireField(f.field_number, WIRE_LEN, rewritten_payload))

    if total_replacements == 0:
        return data, 0

    return encode_fields(new_fields), total_replacements


def rewrite_bytes(
    data: bytes,
    replacements: Mapping[bytes, bytes],
    *,
    max_depth: int = 32,
) -> tuple[bytes, int]:
    """Recursively rewrite bytes inside length-delimited protobuf fields.

    Properly updates all enclosing varint length prefixes when replacement values
    differ in length from their originals. Longer keys are applied first to avoid
    partial prefix collisions. Returns (rewritten_bytes, replacement_count).
    """
    filtered = [(k, v) for k, v in replacements.items() if k and k != v]
    if not filtered or not data:
        return data, 0

    ordered_pairs = sorted(filtered, key=lambda kv: len(kv[0]), reverse=True)
    needles = [k for k, _ in ordered_pairs]
    if not _contains_any(data, needles):
        return data, 0

    return _rewrite_message(data, ordered_pairs, needles, max_depth)


def rewrite_strings(
    data: bytes,
    replacements: Mapping[str, str],
    *,
    max_depth: int = 32,
) -> tuple[bytes, int]:
    """UTF-8 convenience wrapper around rewrite_bytes."""
    byte_map = {k.encode("utf-8"): v.encode("utf-8") for k, v in replacements.items()}
    return rewrite_bytes(data, byte_map, max_depth=max_depth)


def extract_metadata_parent_and_root(blob: bytes) -> tuple[str | None, str | None]:
    """Read f5 (parentConversationId) and f6 (rootConversationId) from trajectory_metadata_blob."""
    if not blob:
        return None, None
    try:
        fields = parse_fields(blob)
    except ProtobufDecodeError:
        return None, None

    parent_id: str | None = None
    root_id: str | None = None

    f5 = get_field(fields, 5)
    if f5 is not None and f5.wire_type == WIRE_LEN and isinstance(f5.value, bytes):
        text = f5.value.decode("utf-8", errors="ignore").strip()
        if text:
            parent_id = text

    f6 = get_field(fields, 6)
    if f6 is not None and f6.wire_type == WIRE_LEN and isinstance(f6.value, bytes):
        text = f6.value.decode("utf-8", errors="ignore").strip()
        if text:
            root_id = text

    return parent_id, root_id


def transform_trajectory_metadata(
    blob: bytes,
    *,
    id_map: Mapping[str, str],
    target_project_id: str,
    target_folder_uri: str = "",
    replacements: Mapping[bytes, bytes] | None = None,
) -> bytes:
    """Transform a trajectory_metadata_blob for the target store.

    Updates embedded UUIDs/paths recursively, remaps f3/f5/f6 via id_map,
    ensures target_folder_uri in f7 when provided, and sets f18 (projectId).
    """
    working = blob
    if working and replacements:
        with suppress(ProtobufDecodeError):
            working, _ = rewrite_bytes(working, replacements)

    fields = parse_fields(working) if working else []

    for fnum in (3, 5, 6):
        existing = get_field(fields, fnum)
        if (
            existing is not None
            and existing.wire_type == WIRE_LEN
            and isinstance(existing.value, bytes)
        ):
            val_str = existing.value.decode("utf-8", errors="ignore")
            if val_str in id_map:
                fields = set_field(fields, fnum, WIRE_LEN, id_map[val_str].encode("utf-8"))

    if target_folder_uri:
        existing_uris = [
            f.value.decode("utf-8", errors="ignore")
            for f in get_fields(fields, 7)
            if f.wire_type == WIRE_LEN and isinstance(f.value, bytes)
        ]
        if target_folder_uri not in existing_uris:
            fields.append(WireField(7, WIRE_LEN, target_folder_uri.encode("utf-8")))

    if target_project_id:
        fields = set_field(fields, 18, WIRE_LEN, target_project_id.encode("utf-8"))

    return encode_fields(fields)


def transform_raw_summary(
    raw_summary: bytes | None,
    *,
    title: str,
    is_root: bool,
    id_map: Mapping[str, str],
    target_project_id: str,
    target_folder_uri: str = "",
    replacements: Mapping[bytes, bytes] | None = None,
    step_count: int = 0,
) -> bytes:
    """Transform a TrajectorySummary protobuf blob for the target store.

    Strips field 20 (source enum), forces field 5 (status) to 1 (IDLE), updates
    title/annotations for root sessions, and transforms embedded field 17
    (trajectoryMetadata).
    """
    if raw_summary:
        working = raw_summary
        if replacements:
            with suppress(ProtobufDecodeError):
                working, _ = rewrite_bytes(working, replacements)
        fields = parse_fields(working)
    else:
        fields = [
            WireField(2, WIRE_VARINT, max(0, step_count)),
            WireField(22, WIRE_VARINT, 4),
            WireField(28, WIRE_VARINT, 4),
        ]

    if is_root and title:
        fields = set_field(fields, 1, WIRE_LEN, title.encode("utf-8"))

    fields = set_field(fields, 5, WIRE_VARINT, 1)

    if target_folder_uri and not get_fields(fields, 9):
        ws_msg = encode_fields(
            [
                WireField(1, WIRE_LEN, target_folder_uri.encode("utf-8")),
                WireField(2, WIRE_LEN, target_folder_uri.encode("utf-8")),
            ]
        )
        fields.append(WireField(9, WIRE_LEN, ws_msg))

    if is_root and title:
        f15 = get_field(fields, 15)
        ann_fields: list[WireField] = []
        if f15 is not None and f15.wire_type == WIRE_LEN and isinstance(f15.value, bytes):
            try:
                ann_fields = parse_fields(f15.value)
            except ProtobufDecodeError:
                ann_fields = []
        ann_fields = set_field(ann_fields, 1, WIRE_LEN, title.encode("utf-8"))
        fields = set_field(fields, 15, WIRE_LEN, encode_fields(ann_fields))

    f17 = get_field(fields, 17)
    meta_bytes = (
        f17.value
        if f17 is not None and f17.wire_type == WIRE_LEN and isinstance(f17.value, bytes)
        else b""
    )
    new_meta = transform_trajectory_metadata(
        meta_bytes,
        id_map=id_map,
        target_project_id=target_project_id,
        target_folder_uri=target_folder_uri,
        replacements=replacements,
    )
    fields = set_field(fields, 17, WIRE_LEN, new_meta)

    fields = remove_field(fields, 20)

    if get_field(fields, 22) is None:
        fields.append(WireField(22, WIRE_VARINT, 4))

    return encode_fields(fields)


def build_checkpoint_title_payload(title: str) -> bytes:
    """Construct a checkpoint step payload with f30.f4 set to title."""
    inner = encode_fields([WireField(4, WIRE_LEN, title.encode("utf-8"))])
    return encode_fields([WireField(30, WIRE_LEN, inner)])


def has_checkpoint_title(step_payload: bytes | None) -> bool:
    """Return True if a checkpoint step payload already carries a non-empty f30.f4 title."""
    if not step_payload:
        return False
    try:
        fields = parse_fields(step_payload)
    except ProtobufDecodeError:
        return False
    f30 = get_field(fields, 30)
    if f30 is None or f30.wire_type != WIRE_LEN or not isinstance(f30.value, bytes):
        return False
    try:
        inner = parse_fields(f30.value)
    except ProtobufDecodeError:
        return False
    f4 = get_field(inner, 4)
    if f4 is None or f4.wire_type != WIRE_LEN or not isinstance(f4.value, bytes):
        return False
    return bool(f4.value.decode("utf-8", errors="ignore").strip())


def update_proto_cache(
    cache_path: Path,
    summaries: Mapping[str, bytes],
    *,
    mtimes_sec: Mapping[str, int] | None = None,
) -> int:
    """Atomically upsert summary entries (and optional mtimes) in a proto cache file.

    Preserves all unrelated entries and unknown top-level fields.
    Returns the number of bytes written.
    """
    existing_summaries: dict[str, bytes] = {}
    existing_mtimes: dict[str, int] = {}
    other_fields: list[WireField] = []

    if cache_path.exists():
        raw = cache_path.read_bytes()
        if raw:
            top_fields = parse_fields(raw)
            for f in top_fields:
                if f.field_number == 1 and f.wire_type == WIRE_LEN and isinstance(f.value, bytes):
                    entry_fields = parse_fields(f.value)
                    k_field = get_field(entry_fields, 1)
                    v_field = get_field(entry_fields, 2)
                    if (
                        k_field is not None
                        and k_field.wire_type == WIRE_LEN
                        and isinstance(k_field.value, bytes)
                        and v_field is not None
                        and v_field.wire_type == WIRE_LEN
                        and isinstance(v_field.value, bytes)
                    ):
                        existing_summaries[k_field.value.decode("utf-8")] = v_field.value
                elif f.field_number == 2 and f.wire_type == WIRE_LEN and isinstance(f.value, bytes):
                    entry_fields = parse_fields(f.value)
                    k_field = get_field(entry_fields, 1)
                    v_field = get_field(entry_fields, 2)
                    if (
                        k_field is not None
                        and k_field.wire_type == WIRE_LEN
                        and isinstance(k_field.value, bytes)
                        and v_field is not None
                        and v_field.wire_type == WIRE_VARINT
                        and isinstance(v_field.value, int)
                    ):
                        existing_mtimes[k_field.value.decode("utf-8")] = v_field.value
                else:
                    other_fields.append(f)

    for cid, payload in summaries.items():
        existing_summaries[cid] = payload

    if mtimes_sec is not None:
        for cid, mtime in mtimes_sec.items():
            existing_mtimes[cid] = mtime

    out_fields: list[WireField] = []
    for cid, payload in existing_summaries.items():
        entry = encode_fields(
            [
                WireField(1, WIRE_LEN, cid.encode("utf-8")),
                WireField(2, WIRE_LEN, payload),
            ]
        )
        out_fields.append(WireField(1, WIRE_LEN, entry))

    for cid, mtime in existing_mtimes.items():
        entry = encode_fields(
            [
                WireField(1, WIRE_LEN, cid.encode("utf-8")),
                WireField(2, WIRE_VARINT, mtime),
            ]
        )
        out_fields.append(WireField(2, WIRE_LEN, entry))

    out_fields.extend(other_fields)
    return atomic_write_bytes(cache_path, encode_fields(out_fields))
