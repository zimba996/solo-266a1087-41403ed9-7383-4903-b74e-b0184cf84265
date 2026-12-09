"""Intel HEX 解析/校验/生成单元测试。"""
from pathlib import Path

from app.hexintel import (
    RECORD_EXT_LINEAR,
    build_hex_text,
    build_record_line,
    parse_hex_text,
)

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def test_cross64_readback_absolute_addresses_and_type04():
    text = (SAMPLES / "cross64_readback.hex").read_text(encoding="ascii")
    img = parse_hex_text(text, "cross64_readback.hex")
    assert img.ok, [i.message for i in img.issues]
    assert len(img.data) == 1024  # 4 个完整 256B 页
    assert img.data[0x0010] == 0x12
    assert img.data[0xFFFF] == 0xFF
    assert img.data[0x10000] == 0x00
    assert img.data[0x10008] == 0xAA
    assert img.data[0x100FF] == 0xFF
    # 04 记录确实把基址切到了 0x0001
    ext = [r for r in img.records if r.rtype == RECORD_EXT_LINEAR]
    assert any(r.upper_base == 0x0001 for r in ext)
    assert img.eof_line is not None


def test_checksum_error_reports_file_and_line():
    img = parse_hex_text(
        (SAMPLES / "checksum_patch.hex").read_text(), "checksum_patch.hex"
    )
    kinds = [(i.kind, i.filename, i.line) for i in img.issues]
    assert ("checksum", "checksum_patch.hex", 2) in kinds
    assert any("正确校验和应为 0xBB" in i.message for i in img.issues)


def test_overlap_reports_line_number():
    img = parse_hex_text(
        (SAMPLES / "overlap_readback.hex").read_text(), "overlap_readback.hex"
    )
    ov = [i for i in img.issues if i.kind == "overlap"]
    assert len(ov) == 1
    assert ov[0].line == 2
    assert "第 1 行" in ov[0].message


def test_tail_truncation_reports_line_and_missing_eof():
    img = parse_hex_text(
        (SAMPLES / "truncated_patch.hex").read_text(), "truncated_patch.hex"
    )
    trunc = [i for i in img.issues if i.kind == "truncation"]
    assert any(i.line == 3 and "截断" in i.message for i in trunc)
    assert any("EOF" in i.message and i.line == 3 for i in trunc)


def test_unsupported_record_type_rejected_with_line():
    # 类型 02（扩展段地址）不在允许集合内，校验和正确
    line = build_record_line(0x0000, 0x02, b"\x00\x00")
    img = parse_hex_text(line + "\n" + ":00000001FF\n", "bad_type.hex")
    rt = [i for i in img.issues if i.kind == "record-type"]
    assert len(rt) == 1
    assert rt[0].line == 1
    assert "0x02" in rt[0].message


def test_non_hex_and_missing_colon():
    img = parse_hex_text("XXXX\n:00000001FF\n", "weird.hex")
    assert any(i.line == 1 for i in img.issues)
    img2 = parse_hex_text("not a hex line\n:00000001FF\n", "weird2.hex")
    assert img2.issues


def test_writer_roundtrip_across_64k():
    wm = {0x0000: 0x01, 0xFFFE: 0x02, 0xFFFF: 0x03, 0x10000: 0x04, 0x10001: 0x05}
    text = build_hex_text(wm)
    img = parse_hex_text(text, "package.hex")
    assert img.ok, [i.message for i in img.issues]
    assert img.data == wm
    # 跨段时生成了 upper=1 的 04 记录
    assert any(r.rtype == 0x04 and r.upper_base == 1 for r in img.records)
    # 最后一行是 EOF
    assert text.rstrip("\n").endswith(":00000001FF")


def test_writer_records_are_checksum_valid():
    wm = {a: (a * 37) & 0xFF for a in range(0x00F0, 0x0120)}
    text = build_hex_text(wm, chunk_size=16)
    img = parse_hex_text(text, "pkg.hex")
    assert not [i for i in img.issues if i.kind == "checksum"]
    assert img.data == wm


def test_empty_input_reported():
    img = parse_hex_text("", "empty.hex")
    assert img.issues and img.issues[0].kind == "empty"
