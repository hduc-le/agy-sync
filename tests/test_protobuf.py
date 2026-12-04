"""Tests for protobuf wire parser, serializer, recursive rewriter, and cache updater."""

from __future__ import annotations

from pathlib import Path

import pytest

from agy_sync.protobuf import (
    WIRE_32BIT,
    WIRE_64BIT,
    WIRE_LEN,
    WIRE_VARINT,
    ProtobufDecodeError,
    WireField,
    build_checkpoint_title_payload,
    decode_varint,
    encode_fields,
    encode_varint,
    extract_metadata_parent_and_root,
    get_field,
    get_fields,
    has_checkpoint_title,
    parse_fields,
    rewrite_bytes,
    rewrite_strings,
    transform_raw_summary,
    transform_trajectory_metadata,
    update_proto_cache,
)


@pytest.mark.parametrize(
    "value",
    [0, 1, 127, 128, 300, 16384, (1 << 32) - 1, (1 << 63) - 1, (1 << 64) - 1],
)
def test_varint_roundtrip(value: int) -> None:
    encoded = encode_varint(value)
    decoded, offset = decode_varint(encoded)
    assert decoded == value
    assert offset == len(encoded)


def test_varint_negative_and_errors() -> None:
    enc = encode_varint(-1)
    val, _ = decode_varint(enc)
    assert val == (1 << 64) - 1

    with pytest.raises(ProtobufDecodeError):
        decode_varint(b"")
    with pytest.raises(ProtobufDecodeError):
        decode_varint(b"\x80\x80")
    with pytest.raises(ProtobufDecodeError):
        decode_varint(b"\x80" * 11)


def test_parse_and_encode_all_wire_types() -> None:
    original = [
        WireField(1, WIRE_VARINT, 42),
        WireField(2, WIRE_64BIT, b"\x01\x02\x03\x04\x05\x06\x07\x08"),
        WireField(3, WIRE_LEN, b"hello world"),
        WireField(4, WIRE_32BIT, b"\xaa\xbb\xcc\xdd"),
    ]
    blob = encode_fields(original)
    parsed = parse_fields(blob)
    assert parsed == original


def test_parse_fields_rejects_malformed_streams() -> None:
    with pytest.raises(ProtobufDecodeError):
        parse_fields(encode_varint(0))
    with pytest.raises(ProtobufDecodeError):
        parse_fields(encode_varint((1 << 3) | 3))
    with pytest.raises(ProtobufDecodeError):
        parse_fields(encode_varint((1 << 3) | WIRE_LEN) + encode_varint(50) + b"short")
    with pytest.raises(ProtobufDecodeError):
        parse_fields(encode_varint((1 << 3) | WIRE_64BIT) + b"\x01\x02")
    with pytest.raises(ProtobufDecodeError):
        parse_fields(encode_varint((1 << 3) | WIRE_32BIT) + b"\x01\x02")


def test_recursive_variable_length_brain_path_rewrite_preserves_wire_integrity() -> None:
    old_cid = "11111111-2222-3333-4444-555555555555"
    new_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    old_brain_path = f"/Users/test/.gemini/antigravity-cli/brain/{old_cid}/notes.md"
    old_rel_path = f"antigravity-cli/brain/{old_cid}/artifact.txt"
    unrelated_text = "User asked about ~/.gemini/antigravity-cli config"

    deep_leaf = encode_fields(
        [
            WireField(1, WIRE_LEN, old_brain_path.encode("utf-8")),
            WireField(2, WIRE_LEN, old_rel_path.encode("utf-8")),
            WireField(3, WIRE_LEN, unrelated_text.encode("utf-8")),
            WireField(4, WIRE_VARINT, 99),
        ]
    )
    mid_msg = encode_fields(
        [
            WireField(1, WIRE_LEN, b"tool_call"),
            WireField(5, WIRE_LEN, deep_leaf),
            WireField(6, WIRE_32BIT, b"\x01\x02\x03\x04"),
        ]
    )
    outer_msg = encode_fields(
        [
            WireField(10, WIRE_LEN, mid_msg),
            WireField(12, WIRE_LEN, f"ref:{old_cid}".encode()),
        ]
    )

    replacements = {
        f"/Users/test/.gemini/antigravity-cli/brain/{old_cid}": (
            f"/Users/test/.gemini/antigravity/brain/{new_cid}"
        ),
        f"antigravity-cli/brain/{old_cid}": f"antigravity/brain/{new_cid}",
        old_cid: new_cid,
    }
    rewritten, count = rewrite_strings(outer_msg, replacements)
    assert count == 3
    assert len(rewritten) == len(outer_msg) - 8

    outer_fields = parse_fields(rewritten)
    assert [f.field_number for f in outer_fields] == [10, 12]
    assert outer_fields[1].value == f"ref:{new_cid}".encode()

    mid_fields = parse_fields(outer_fields[0].value)  # type: ignore[arg-type]
    assert [f.field_number for f in mid_fields] == [1, 5, 6]
    assert mid_fields[2].value == b"\x01\x02\x03\x04"

    leaf_fields = parse_fields(mid_fields[1].value)  # type: ignore[arg-type]
    expected_full = f"/Users/test/.gemini/antigravity/brain/{new_cid}/notes.md".encode()
    assert leaf_fields[0].value == expected_full
    assert leaf_fields[1].value == f"antigravity/brain/{new_cid}/artifact.txt".encode()
    assert leaf_fields[2].value == unrelated_text.encode("utf-8")
    assert leaf_fields[3].value == 99


def test_recursive_rewrite_handles_length_growth_desktop_to_cli() -> None:
    old_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    new_cid = "99999999-8888-7777-6666-555555555555"

    long_prefix = "x" * 90
    path_str = f"{long_prefix}/antigravity/brain/{old_cid}"
    inner = encode_fields([WireField(1, WIRE_LEN, path_str.encode("utf-8"))])
    outer = encode_fields([WireField(2, WIRE_LEN, inner)])

    rewritten, count = rewrite_bytes(
        outer,
        {f"antigravity/brain/{old_cid}".encode(): f"antigravity-cli/brain/{new_cid}".encode()},
    )
    assert count == 1
    parsed_outer = parse_fields(rewritten)
    parsed_inner = parse_fields(parsed_outer[0].value)  # type: ignore[arg-type]
    assert parsed_inner[0].value == f"{long_prefix}/antigravity-cli/brain/{new_cid}".encode()


def test_transform_trajectory_metadata_and_extract_parent_root() -> None:
    root_old = "11111111-1111-1111-1111-111111111111"
    parent_old = "22222222-2222-2222-2222-222222222222"
    root_new = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    parent_new = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

    blob = encode_fields(
        [
            WireField(5, WIRE_LEN, parent_old.encode()),
            WireField(6, WIRE_LEN, root_old.encode()),
            WireField(7, WIRE_LEN, b"file:///Users/test/repo"),
            WireField(17, WIRE_VARINT, 2),
            WireField(18, WIRE_LEN, b"default-cli-project"),
        ]
    )
    assert extract_metadata_parent_and_root(blob) == (parent_old, root_old)

    transformed = transform_trajectory_metadata(
        blob,
        id_map={root_old: root_new, parent_old: parent_new},
        target_project_id="proj-desktop-123",
        target_folder_uri="file:///Users/test",
    )
    assert extract_metadata_parent_and_root(transformed) == (parent_new, root_new)
    fields = parse_fields(transformed)
    assert get_field(fields, 18) == WireField(18, WIRE_LEN, b"proj-desktop-123")
    uris = [f.value for f in get_fields(fields, 7)]
    assert uris == [b"file:///Users/test/repo", b"file:///Users/test"]
    assert get_field(fields, 17) == WireField(17, WIRE_VARINT, 2)


def test_transform_raw_summary_strips_f20_forces_idle_and_updates_meta() -> None:
    old_cid = "11111111-1111-1111-1111-111111111111"
    new_cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    meta = encode_fields(
        [
            WireField(6, WIRE_LEN, old_cid.encode()),
            WireField(18, WIRE_LEN, b"default-cli-project"),
        ]
    )
    raw = encode_fields(
        [
            WireField(1, WIRE_LEN, b"Old Title"),
            WireField(2, WIRE_VARINT, 12),
            WireField(5, WIRE_VARINT, 2),
            WireField(15, WIRE_LEN, encode_fields([WireField(1, WIRE_LEN, b"Old Title")])),
            WireField(17, WIRE_LEN, meta),
            WireField(20, WIRE_VARINT, 17),
            WireField(22, WIRE_VARINT, 4),
        ]
    )

    out = transform_raw_summary(
        raw,
        title="New Title",
        is_root=True,
        id_map={old_cid: new_cid},
        target_project_id="proj-1",
        target_folder_uri="file:///Users/test/proj",
        replacements={old_cid.encode(): new_cid.encode()},
        step_count=12,
    )
    fields = parse_fields(out)
    assert get_field(fields, 20) is None
    assert get_field(fields, 5) == WireField(5, WIRE_VARINT, 1)
    assert get_field(fields, 1) == WireField(1, WIRE_LEN, b"New Title")
    f15 = get_field(fields, 15)
    assert f15 is not None and isinstance(f15.value, bytes)
    assert get_field(parse_fields(f15.value), 1) == WireField(1, WIRE_LEN, b"New Title")
    f17 = get_field(fields, 17)
    assert f17 is not None and isinstance(f17.value, bytes)
    meta_fields = parse_fields(f17.value)
    assert get_field(meta_fields, 6) == WireField(6, WIRE_LEN, new_cid.encode())
    assert get_field(meta_fields, 18) == WireField(18, WIRE_LEN, b"proj-1")
    assert len(get_fields(fields, 9)) == 1


def test_checkpoint_title_helpers() -> None:
    payload = build_checkpoint_title_payload("My Session Title")
    assert has_checkpoint_title(payload) is True
    assert has_checkpoint_title(b"") is False
    assert has_checkpoint_title(b"\xff\xff\xff") is False


def test_update_proto_cache_preserves_existing_and_unknown_fields(tmp_path: Path) -> None:
    cache_path = tmp_path / "agyhub_summaries_proto.pb"

    existing_entry = encode_fields(
        [
            WireField(1, WIRE_LEN, b"existing-cid"),
            WireField(2, WIRE_LEN, b"existing-summary"),
        ]
    )
    existing_mtime = encode_fields(
        [
            WireField(1, WIRE_LEN, b"existing-cid"),
            WireField(2, WIRE_VARINT, 1700000000),
        ]
    )
    unknown_field = WireField(99, WIRE_VARINT, 777)
    cache_path.write_bytes(
        encode_fields(
            [
                WireField(1, WIRE_LEN, existing_entry),
                WireField(2, WIRE_LEN, existing_mtime),
                unknown_field,
            ]
        )
    )

    written = update_proto_cache(
        cache_path,
        {"new-cid": b"new-summary"},
        mtimes_sec={"new-cid": 1700000123},
    )
    assert written > 0

    top = parse_fields(cache_path.read_bytes())
    summaries = {}
    mtimes = {}
    for f in top:
        if f.field_number == 1 and isinstance(f.value, bytes):
            ef = parse_fields(f.value)
            k = get_field(ef, 1)
            v = get_field(ef, 2)
            assert k is not None and v is not None
            summaries[k.value] = v.value
        elif f.field_number == 2 and isinstance(f.value, bytes):
            ef = parse_fields(f.value)
            k = get_field(ef, 1)
            v = get_field(ef, 2)
            assert k is not None and v is not None
            mtimes[k.value] = v.value

    assert summaries == {b"existing-cid": b"existing-summary", b"new-cid": b"new-summary"}
    assert mtimes == {b"existing-cid": 1700000000, b"new-cid": 1700000123}
    assert get_field(top, 99) == unknown_field
