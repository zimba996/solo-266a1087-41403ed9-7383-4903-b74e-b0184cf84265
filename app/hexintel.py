"""温度记录仪参数配包工具 —— Intel HEX 解析、校验与生成。

只接受三种记录：
    00 数据记录
    01 文件结束记录（EOF）
    04 扩展线性地址记录（高 16 位基址）

所有错误都携带文件名与行号，便于维修员定位坏行。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

RECORD_DATA = 0x00
RECORD_EOF = 0x01
RECORD_EXT_LINEAR = 0x04
ALLOWED_TYPES = (RECORD_DATA, RECORD_EOF, RECORD_EXT_LINEAR)

KIND_LABELS = {
    "checksum": "校验和错误",
    "overlap": "地址重叠",
    "truncation": "尾部截断",
    "format": "格式错误",
    "record-type": "记录类型不支持",
    "empty": "文件为空",
    "missing-original": "补丁地址缺原值",
    "gap": "待擦页读回缺口",
}


@dataclass
class Issue:
    """一条可展示的问题。file/line 为 Intel HEX 定位信息。"""

    message: str
    filename: str | None = None
    line: int | None = None
    kind: str = "format"
    address: int | None = None

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "kind_label": KIND_LABELS.get(self.kind, self.kind),
            "message": self.message,
            "filename": self.filename,
            "line": self.line,
            "address": self.address,
            "address_hex": f"0x{self.address:04X}" if self.address is not None else None,
        }

    def location(self) -> str:
        parts = []
        if self.filename:
            parts.append(self.filename)
        if self.line is not None:
            parts.append(f"第 {self.line} 行")
        return " · ".join(parts)


@dataclass
class HexRecord:
    line_no: int
    raw: str
    length: int
    addr_field: int
    rtype: int
    data: bytes
    checksum: int
    upper_base: int
    abs_start: int = 0


@dataclass
class HexImage:
    filename: str
    records: list[HexRecord] = field(default_factory=list)
    #: 绝对地址 -> 字节（仅 00 记录）
    data: dict[int, int] = field(default_factory=dict)
    #: 绝对地址 -> 首次写入该行的行号
    data_line: dict[int, int] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    eof_line: int | None = None
    line_count: int = 0

    @property
    def ok(self) -> bool:
        return not self.issues

    def data_records(self) -> list[HexRecord]:
        return [r for r in self.records if r.rtype == RECORD_DATA]


def parse_hex_text(text: str, filename: str = "<upload>") -> HexImage:
    """解析 Intel HEX 文本。

    与严格解析器不同，本函数尽量逐行收集全部问题（校验和/重叠/截断/类型），
    调用方根据 ``image.issues`` 决定是否允许进入配包流程。
    """
    image = HexImage(filename=filename)

    # 按行切分；兼容 CRLF 与文件末尾有无换行。
    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines = raw_lines[:-1]
    image.line_count = len(raw_lines)

    if not raw_lines or all(line.strip() == "" for line in raw_lines):
        image.issues.append(
            Issue("文件内容为空，没有任何 Intel HEX 记录", filename, 1, "empty")
        )
        return image

    upper = 0  # 04 记录给出的高 16 位基址，缺省为 0
    seen_eof = False
    # 已出现的数据区间 [start, end)，用于重叠检测
    intervals: list[tuple[int, int, int]] = []

    for line_no, raw_line in enumerate(raw_lines, start=1):
        line = raw_line.rstrip("\r")

        if line == "":
            image.issues.append(
                Issue("空行：Intel HEX 记录行不能为空", filename, line_no, "format")
            )
            continue

        if not line.startswith(":"):
            image.issues.append(
                Issue(
                    f"记录行必须以 ':' 开头，实际以 {line[:1]!r} 开头：{line[:40]}",
                    filename,
                    line_no,
                    "format",
                )
            )
            continue

        body = line[1:]
        if not body or any(c not in "0123456789abcdefABCDEF" for c in body):
            image.issues.append(
                Issue("记录含非十六进制字符或缺少字段", filename, line_no, "format")
            )
            continue

        if len(body) < 8:
            image.issues.append(
                Issue(
                    f"记录过短：冒号后仅 {len(body)} 个十六进制字符，"
                    "至少需要 8 个（长度 2 + 地址 4 + 类型 2）",
                    filename,
                    line_no,
                    "truncation",
                )
            )
            continue

        length = int(body[0:2], 16)
        addr_field = int(body[2:6], 16)
        rtype = int(body[6:8], 16)
        expected_body_len = 8 + 2 * length + 2  # 长度/地址/类型 + 数据 + 校验

        if len(body) < expected_body_len:
            image.issues.append(
                Issue(
                    f"记录被截断：长度字段声明 {length} 个数据字节，"
                    f"整行应有 {expected_body_len} 个十六进制字符（含校验），"
                    f"实际只有 {len(body)} 个，行尾不完整",
                    filename,
                    line_no,
                    "truncation",
                )
            )
            continue

        if len(body) > expected_body_len:
            image.issues.append(
                Issue(
                    f"记录过长：按长度字段本行应为 {expected_body_len} 个十六进制字符，"
                    f"实际有 {len(body)} 个，存在多余字符",
                    filename,
                    line_no,
                    "format",
                )
            )

        data_hex = body[8 : 8 + 2 * length]
        checksum_hex = body[8 + 2 * length : 8 + 2 * length + 2]
        try:
            rec_data = bytes.fromhex(data_hex)
            checksum = int(checksum_hex, 16)
        except ValueError:
            image.issues.append(
                Issue("数据或校验字段不是合法十六进制", filename, line_no, "format")
            )
            continue

        # 校验和：长度 + 地址高低 + 类型 + 数据 + 校验字节，按字节求和低 8 位为 0。
        sum_without_cksum = (
            length
            + ((addr_field >> 8) & 0xFF)
            + (addr_field & 0xFF)
            + rtype
            + sum(rec_data)
        )
        correct_cksum = (-sum_without_cksum) & 0xFF
        if (sum_without_cksum + checksum) & 0xFF != 0:
            image.issues.append(
                Issue(
                    f"校验和错误：记录校验字节为 0x{checksum:02X}，"
                    f"正确校验和应为 0x{correct_cksum:02X}",
                    filename,
                    line_no,
                    "checksum",
                )
            )

        if rtype not in ALLOWED_TYPES:
            image.issues.append(
                Issue(
                    f"不支持的记录类型 0x{rtype:02X}；本配包只允许 "
                    "00（数据）、01（EOF）、04（扩展线性地址）",
                    filename,
                    line_no,
                    "record-type",
                )
            )
            continue

        record = HexRecord(
            line_no=line_no,
            raw=line,
            length=length,
            addr_field=addr_field,
            rtype=rtype,
            data=rec_data,
            checksum=checksum,
            upper_base=upper,
        )

        if rtype == RECORD_EOF:
            if length != 0:
                image.issues.append(
                    Issue(
                        f"01 EOF 记录长度必须为 0，实际长度字段为 {length}",
                        filename,
                        line_no,
                        "format",
                    )
                )
            if seen_eof:
                image.issues.append(
                    Issue("出现重复的 01 EOF 结束记录", filename, line_no, "format")
                )
            seen_eof = True
            image.eof_line = line_no
            image.records.append(record)
            continue

        if rtype == RECORD_EXT_LINEAR:
            if length != 2:
                image.issues.append(
                    Issue(
                        f"04 扩展线性地址记录的数据长度必须为 2，实际为 {length}",
                        filename,
                        line_no,
                        "format",
                    )
                )
                continue
            upper = (rec_data[0] << 8) | rec_data[1]
            record.upper_base = upper
            image.records.append(record)
            continue

        # rtype == 00 数据记录
        if seen_eof:
            image.issues.append(
                Issue(
                    "01 EOF 结束记录之后仍有 00 数据记录，文件顺序非法",
                    filename,
                    line_no,
                    "format",
                )
            )

        abs_start = (upper << 16) | addr_field
        record.abs_start = abs_start
        image.records.append(record)

        if length > 0:
            end = abs_start + length
            for prev_start, prev_end, prev_line in intervals:
                if abs_start < prev_end and prev_start < end:
                    image.issues.append(
                        Issue(
                            f"地址重叠：本记录数据区间 "
                            f"0x{abs_start:08X}–0x{end - 1:08X} 与第 {prev_line} 行的 "
                            f"0x{prev_start:08X}–0x{prev_end - 1:08X} 重叠",
                            filename,
                            line_no,
                            "overlap",
                            address=abs_start,
                        )
                    )
                    break
            intervals.append((abs_start, end, line_no))

            for offset, byte in enumerate(rec_data):
                addr = abs_start + offset
                if addr not in image.data:
                    image.data[addr] = byte
                    image.data_line[addr] = line_no

    if not seen_eof:
        image.issues.append(
            Issue(
                f"缺少 01 EOF 结束记录（共 {image.line_count} 行），"
                "文件疑似在尾部被截断",
                filename,
                max(image.line_count, 1),
                "truncation",
            )
        )

    return image


def build_record_line(addr16: int, rtype: int, payload: bytes) -> str:
    """构造一条带正确校验和的 Intel HEX 记录行（不含换行）。"""
    header = bytes(
        [len(payload), (addr16 >> 8) & 0xFF, addr16 & 0xFF, rtype & 0xFF]
    )
    body = header + payload
    checksum = (-sum(body)) & 0xFF
    return ":" + body.hex().upper() + f"{checksum:02X}"


def build_hex_text(write_map: dict[int, int], chunk_size: int = 32) -> str:
    """把 {绝对地址: 字节} 编码为 Intel HEX 文本。

    - 连续地址合并为一条数据记录，单条载荷不超过 ``chunk_size``；
    - 记录不跨越 64 KiB 边界，跨段时自动插入 04 记录；
    - 末尾追加 01 EOF。
    """
    if chunk_size < 1 or chunk_size > 255:
        raise ValueError("chunk_size 必须在 1..255 之间")

    addresses = sorted(write_map)
    lines: list[str] = []
    current_upper = 0  # 与常见工具一致：缺省高 16 位为 0，仅在切换时发 04

    i = 0
    total = len(addresses)
    while i < total:
        start_addr = addresses[i]
        upper = start_addr >> 16
        if upper != current_upper:
            lines.append(build_record_line(0, RECORD_EXT_LINEAR, upper.to_bytes(2, "big")))
            current_upper = upper

        low = start_addr & 0xFFFF
        boundary_cap = 0x10000 - low  # 本 64 KiB 段内剩余字节数
        take = min(chunk_size, boundary_cap)

        chunk_addrs: list[int] = []
        j = i
        while j < total and len(chunk_addrs) < take:
            expected_addr = start_addr + len(chunk_addrs)
            if addresses[j] != expected_addr:
                break
            chunk_addrs.append(addresses[j])
            j += 1

        payload = bytes(write_map[a] for a in chunk_addrs)
        lines.append(build_record_line(low, RECORD_DATA, payload))
        i = j

    lines.append(build_record_line(0, RECORD_EOF, b""))
    return "\n".join(lines) + "\n"


def parse_hex_bytes(raw: bytes, filename: str = "<upload>") -> HexImage:
    """从上传原始字节解析（Intel HEX 为 ASCII 文本，非法字节交由行校验报错）。"""
    text = raw.decode("ascii", errors="replace")
    return parse_hex_text(text, filename)
