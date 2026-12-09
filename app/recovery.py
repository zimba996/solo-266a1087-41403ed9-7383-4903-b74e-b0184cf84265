"""读回档恢复：两份“同一记录仪、同一刷写状态”的不完整读回 HEX 的容错合并。

与配包入口（``hexintel.parse_hex_text`` 的整档严格校验）不同，恢复入口面向
“读回档本身就可能缺尾、坏行、04 损坏”的现场文件，采用以下取证规则：

1. 只采用**校验和通过**且**绝对地址可确认**的 ``00`` 数据记录；
2. 尾部截断只丢弃最后不完整的一行，此前已确认的数据全部保留；
3. 损坏的 ``04`` 记录（校验和错 / 长度不为 2 / 行被截断）或类型不明、
   不受支持的坏行（如 ``02/03/05`` 或连类型字段都读不出的行）会使高 16 位
   基址失去依据：从该行起、到下一条**有效 04** 之前的所有 ``00`` 数据一律不采用；
4. 两份读回按绝对地址合并证据：同一地址出现不一致的值即为冲突；
5. 选定页范围内，只有 ``256`` 个地址全部有证据且同址无冲突的页，
   才会被收入可下载的恢复备份 HEX；需要补读的页标出第一个
   “缺失”或“冲突”的绝对地址；
6. 生成的 HEX 重新解析回读，逐地址核对地址与值一致。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .hexintel import (
    RECORD_DATA,
    RECORD_EOF,
    RECORD_EXT_LINEAR,
    build_hex_text,
    parse_hex_text,
)

PAGE_SIZE = 256
#: 单次范围查询允许的最大页数（离线小工具，防止误填超大跨度）
MAX_RANGE_PAGES = 65536
ADDR_SPACE_MAX_PAGE_START = 0xFFFF_FF00

HEX_CHARS = set("0123456789abcdefABCDEF")

#: 恢复入口同样只认识这三类记录；其余类型按“类型不明的坏行”处理
ALLOWED_RECOVERY_TYPES = (RECORD_DATA, RECORD_EOF, RECORD_EXT_LINEAR)


class RangeError(ValueError):
    """页范围参数无法解析或不合法。"""


@dataclass
class Observation:
    """某个绝对地址上的一条已采纳字节证据。"""

    source: str
    line: int
    value: int

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "line": self.line,
            "value": self.value,
            "value_hex": f"0x{self.value:02X}",
        }


@dataclass
class RecoveryDiagnostic:
    """一行的取证结论。``basis_invalidated=True`` 表示该行动摇了高地址依据。"""

    line: int | None
    kind: str  # checksum/truncation/format/record-type/basis-lost/blank/info/eof-missing
    severity: str  # error / warn / info
    message: str
    basis_invalidated: bool = False
    rtype: int | None = None

    def to_dict(self) -> dict:
        return {
            "line": self.line,
            "kind": self.kind,
            "severity": self.severity,
            "message": self.message,
            "basis_invalidated": self.basis_invalidated,
            "rtype": self.rtype,
        }


@dataclass
class BasisGap:
    """高地址依据失效的行区间：``start_line`` 坏行，``end_line`` 为下一条有效 04
    （None 表示直到文件尾都没有重新建立依据）。"""

    start_line: int
    end_line: int | None
    reason: str

    def to_dict(self) -> dict:
        return {
            "start_line": self.start_line,
            "end_line": self.end_line,
            "end_line_label": "文件尾" if self.end_line is None else f"第 {self.end_line} 行",
            "reason": self.reason,
        }


@dataclass
class AdoptedRecord:
    line_no: int
    abs_start: int
    length: int
    upper: int


@dataclass
class RecoveryFile:
    filename: str
    line_count: int = 0
    #: 绝对地址 -> 该地址上的全部采纳观测
    observations: dict[int, list[Observation]] = field(default_factory=dict)
    adopted_records: list[AdoptedRecord] = field(default_factory=list)
    diagnostics: list[RecoveryDiagnostic] = field(default_factory=list)
    basis_gaps: list[BasisGap] = field(default_factory=list)
    eof_line: int | None = None
    usable_data_bytes: int = 0
    min_address: int | None = None
    max_address: int | None = None

    @property
    def unique_address_count(self) -> int:
        return len(self.observations)

    def summary_dict(self) -> dict:
        err = sum(1 for d in self.diagnostics if d.severity == "error")
        warn = sum(1 for d in self.diagnostics if d.severity == "warn")
        info = sum(1 for d in self.diagnostics if d.severity == "info")
        return {
            "filename": self.filename,
            "line_count": self.line_count,
            "eof_line": self.eof_line,
            "adopted_records": len(self.adopted_records),
            "usable_data_bytes": self.usable_data_bytes,
            "unique_address_count": self.unique_address_count,
            "min_address": self.min_address,
            "min_address_hex": (
                f"0x{self.min_address:04X}" if self.min_address is not None else None
            ),
            "max_address": self.max_address,
            "max_address_hex": (
                f"0x{self.max_address:04X}" if self.max_address is not None else None
            ),
            "error_count": err,
            "warn_count": warn,
            "info_count": info,
            "basis_gaps": [g.to_dict() for g in self.basis_gaps],
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }


def parse_recovery_text(text: str, filename: str = "<upload>") -> RecoveryFile:
    """容错解析一份读回 HEX，只产出“可确认”的地址证据与诊断信息。"""
    rf = RecoveryFile(filename=filename)

    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines = raw_lines[:-1]
    rf.line_count = len(raw_lines)

    if not raw_lines or all(line.strip() == "" for line in raw_lines):
        rf.diagnostics.append(
            RecoveryDiagnostic(
                1, "empty", "error", "文件内容为空，没有任何 Intel HEX 记录，本档无可用证据"
            )
        )
        return rf

    upper = 0  # 缺省高 16 位为 0（Intel HEX 约定），初始依据成立
    basis_valid = True
    open_gap: BasisGap | None = None
    seen_eof = False

    def invalidate(line_no: int, kind: str, message: str, rtype: int | None) -> None:
        """从本行起高地址依据失效，直到下一条有效 04。"""
        nonlocal basis_valid, open_gap
        basis_valid = False
        if open_gap is None:
            open_gap = BasisGap(start_line=line_no, end_line=None, reason=message)
            rf.basis_gaps.append(open_gap)
        rf.diagnostics.append(
            RecoveryDiagnostic(line_no, kind, "error", message, True, rtype)
        )

    def restore_basis(line_no: int) -> None:
        nonlocal basis_valid, open_gap
        basis_valid = True
        if open_gap is not None:
            open_gap.end_line = line_no
            open_gap = None

    for line_no, raw_line in enumerate(raw_lines, start=1):
        line = raw_line.rstrip("\r")

        if line == "":
            rf.diagnostics.append(
                RecoveryDiagnostic(line_no, "blank", "info", "空行已忽略")
            )
            continue

        if seen_eof:
            rf.diagnostics.append(
                RecoveryDiagnostic(
                    line_no,
                    "eof-after",
                    "warn",
                    "01 EOF 结束记录之后的多余行未采用",
                )
            )
            continue

        if not line.startswith(":"):
            invalidate(
                line_no,
                "format",
                f"记录行必须以 ':' 开头，实际以 {line[:1]!r} 开头：{line[:40]}；"
                "该行记录类型无法确认，高地址依据失效，直到下一条有效 04",
                None,
            )
            continue

        body = line[1:]
        if not body or any(c not in HEX_CHARS for c in body):
            invalidate(
                line_no,
                "format",
                "记录含非十六进制字符或缺少字段，记录类型无法确认；"
                "高地址依据失效，直到下一条有效 04",
                None,
            )
            continue

        if len(body) < 8:
            invalidate(
                line_no,
                "truncation",
                f"记录过短：冒号后仅 {len(body)} 个十六进制字符，不足 8 个"
                "（长度/地址/类型字段），无法确认记录类型；"
                "高地址依据失效，直到下一条有效 04",
                None,
            )
            continue

        length = int(body[0:2], 16)
        addr_field = int(body[2:6], 16)
        rtype = int(body[6:8], 16)
        expected_body_len = 8 + 2 * length + 2

        rec_data = b""
        checksum: int | None = None
        checksum_ok = False
        if len(body) >= expected_body_len:
            data_hex = body[8 : 8 + 2 * length]
            checksum_hex = body[8 + 2 * length : 8 + 2 * length + 2]
            try:
                rec_data = bytes.fromhex(data_hex)
                checksum = int(checksum_hex, 16)
                sum_without = (
                    length
                    + ((addr_field >> 8) & 0xFF)
                    + (addr_field & 0xFF)
                    + rtype
                    + sum(rec_data)
                )
                checksum_ok = ((sum_without + checksum) & 0xFF) == 0
            except ValueError:
                checksum_ok = False

        # 不认识的记录类型：对本工具即“类型不明的坏行”，动摇高地址依据
        if rtype not in ALLOWED_RECOVERY_TYPES:
            invalidate(
                line_no,
                "record-type",
                f"不支持或类型不明的记录类型 0x{rtype:02X}（恢复只采用 00/01/04）；"
                "该行起高地址失去依据，到下一条有效 04 之间的数据不采用",
                rtype,
            )
            continue

        # 行长度与长度字段不一致（截断或多余字符）：本行不可采用
        if len(body) != expected_body_len:
            if len(body) < expected_body_len:
                msg = (
                    f"记录被截断：长度字段声明 {length} 个数据字节，整行应有 "
                    f"{expected_body_len} 个十六进制字符（含校验），实际只有 "
                    f"{len(body)} 个，行尾不完整；本行不采用"
                )
                kind = "truncation"
            else:
                msg = (
                    f"记录过长：按长度字段本行应为 {expected_body_len} 个十六进制字符，"
                    f"实际有 {len(body)} 个，存在多余字符；本行不采用"
                )
                kind = "format"
            if rtype == RECORD_EXT_LINEAR:
                invalidate(
                    line_no,
                    kind,
                    msg + "；该 04 记录损坏，不能提供高 16 位基址，"
                    "高地址依据失效直到下一条有效 04",
                    rtype,
                )
            else:
                rf.diagnostics.append(
                    RecoveryDiagnostic(line_no, kind, "error", msg, False, rtype)
                )
            continue

        # 行结构完整：校验和不通过的记录一律不采用
        if not checksum_ok:
            correct_cksum = (
                -(
                    length
                    + ((addr_field >> 8) & 0xFF)
                    + (addr_field & 0xFF)
                    + rtype
                    + sum(rec_data)
                )
            ) & 0xFF
            msg = (
                f"校验和错误：记录校验字节为 0x{checksum:02X}，"
                f"正确校验和应为 0x{correct_cksum:02X}；本行不采用"
            )
            if rtype == RECORD_EXT_LINEAR:
                invalidate(
                    line_no,
                    "checksum",
                    msg + "；损坏的 04 不能提供高 16 位基址，"
                    "高地址依据失效直到下一条有效 04",
                    rtype,
                )
            else:
                rf.diagnostics.append(
                    RecoveryDiagnostic(line_no, "checksum", "error", msg, False, rtype)
                )
            continue

        # ---- 校验通过且类型受支持 ----
        if rtype == RECORD_EOF:
            if length != 0:
                rf.diagnostics.append(
                    RecoveryDiagnostic(
                        line_no,
                        "format",
                        "warn",
                        f"01 EOF 记录长度必须为 0，实际为 {length}；仍按文件结束处理",
                        False,
                        rtype,
                    )
                )
            rf.eof_line = line_no
            seen_eof = True
            continue

        if rtype == RECORD_EXT_LINEAR:
            if length != 2:
                invalidate(
                    line_no,
                    "format",
                    f"04 扩展线性地址记录的数据长度必须为 2，实际为 {length}；"
                    "该 04 记录损坏，高地址依据失效直到下一条有效 04",
                    rtype,
                )
                continue
            upper = (rec_data[0] << 8) | rec_data[1]
            restore_basis(line_no)
            rf.diagnostics.append(
                RecoveryDiagnostic(
                    line_no,
                    "info",
                    "info",
                    f"有效 04 记录：高 16 位基址 = 0x{upper:04X}，"
                    f"本段绝对地址 0x{upper << 16:08X}–0x{((upper + 1) << 16) - 1:08X}",
                    False,
                    rtype,
                )
            )
            continue

        # rtype == 00 数据记录
        if not basis_valid:
            rf.diagnostics.append(
                RecoveryDiagnostic(
                    line_no,
                    "basis-lost",
                    "warn",
                    f"数据记录行内地址字段 0x{addr_field:04X} 所依赖的高地址依据"
                    "来自已损坏的 04 或类型不明坏行；在遇到下一条有效 04 之前，"
                    "本记录不能确认绝对地址，不予采用",
                    False,
                    rtype,
                )
            )
            continue

        abs_start = (upper << 16) | addr_field
        rf.adopted_records.append(
            AdoptedRecord(line_no=line_no, abs_start=abs_start, length=length, upper=upper)
        )
        rf.usable_data_bytes += length
        for offset, byte in enumerate(rec_data):
            addr = abs_start + offset
            rf.observations.setdefault(addr, []).append(
                Observation(source=filename, line=line_no, value=byte)
            )
            rf.min_address = addr if rf.min_address is None else min(rf.min_address, addr)
            rf.max_address = addr if rf.max_address is None else max(rf.max_address, addr)

    if rf.eof_line is None and not any(d.kind == "empty" for d in rf.diagnostics):
        rf.diagnostics.append(
            RecoveryDiagnostic(
                rf.line_count,
                "eof-missing",
                "info",
                f"文件缺少 01 EOF 结束记录（共 {rf.line_count} 行），可能在尾部被截断；"
                "最后不完整行已丢弃，此前校验通过且地址可确认的数据不受影响",
            )
        )

    return rf


def parse_recovery_bytes(raw: bytes, filename: str = "<upload>") -> RecoveryFile:
    return parse_recovery_text(raw.decode("ascii", errors="replace"), filename)


# ---------------------------------------------------------------------------
# 范围解析与默认范围
# ---------------------------------------------------------------------------

def parse_page_token(token: object) -> int:
    """把页地址输入解析为整数（十六进制页首绝对地址；接受 int）。"""
    if isinstance(token, int) and not isinstance(token, bool):
        return token
    text = str(token).strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    if not text:
        raise RangeError("页范围地址为空")
    try:
        return int(text, 16)
    except ValueError:
        raise RangeError(
            f"无法解析页地址 {token!r}：请输入十六进制页首绝对地址，例如 0x0000、0x0100、0x10000"
        )


def resolve_range(
    start: object = None,
    end: object = None,
    start_page: object = None,
    end_page: object = None,
) -> tuple[int, int]:
    """返回对齐到 256 B 页边界的 ``(起始页首地址, 结束页首地址)``（含两端页）。"""
    if start_page is not None:
        start = int(start_page) * PAGE_SIZE
    if end_page is not None:
        end = int(end_page) * PAGE_SIZE
    if start is None or end is None:
        raise RangeError("必须同时给出起始页与结束页")

    start_addr = parse_page_token(start) & ~(PAGE_SIZE - 1)
    end_addr = parse_page_token(end) & ~(PAGE_SIZE - 1)
    if start_addr > end_addr:
        raise RangeError(
            f"起始页 {start_addr:04X} 晚于结束页 {end_addr:04X}，请重新选择页范围"
        )
    if end_addr > ADDR_SPACE_MAX_PAGE_START:
        raise RangeError("结束页超出 32 位 Intel HEX 地址空间（最大页首 0xFFFFFF00）")
    page_count = (end_addr - start_addr) // PAGE_SIZE + 1
    if page_count > MAX_RANGE_PAGES:
        raise RangeError(
            f"所选范围共 {page_count} 页，超过单次上限 {MAX_RANGE_PAGES} 页，请缩小范围"
        )
    return start_addr, end_addr


def default_range(files: list[RecoveryFile]) -> tuple[int, int]:
    """上传后的默认范围：覆盖全部已确认证据的最小连续页跨度（必要时截断到上限）。"""
    page_starts = [
        addr & ~(PAGE_SIZE - 1)
        for f in files
        for addr in f.observations
    ]
    if not page_starts:
        return 0, 0
    start = min(page_starts)
    end = max(page_starts)
    if (end - start) // PAGE_SIZE + 1 > MAX_RANGE_PAGES:
        end = start + (MAX_RANGE_PAGES - 1) * PAGE_SIZE
    return start, end


def suggested_clusters(files: list[RecoveryFile]) -> list[dict]:
    """按 04 高 16 位段聚合“有证据的页簇”，供页面一键切换范围。"""
    clusters: dict[int, list[int]] = {}
    for f in files:
        for addr in f.observations:
            upper = addr >> 16
            page_low = (addr & 0xFFFF) & ~(PAGE_SIZE - 1)
            bucket = clusters.setdefault(upper, [page_low, page_low])
            if page_low < bucket[0]:
                bucket[0] = page_low
            if page_low > bucket[1]:
                bucket[1] = page_low
    result = []
    for upper in sorted(clusters):
        low_start, low_end = clusters[upper]
        result.append(
            {
                "start": (upper << 16) | low_start,
                "end": (upper << 16) | low_end,
                "start_hex": f"0x{(upper << 16) | low_start:04X}",
                "end_hex": f"0x{(upper << 16) | low_end:04X}",
                "label": f"地址段 0x{upper:04X}：{((upper << 16) | low_start):04X}–{((upper << 16) | low_end):04X}",
            }
        )
    return result


# ---------------------------------------------------------------------------
# 页级合并判定
# ---------------------------------------------------------------------------

@dataclass
class PageReport:
    page_start: int
    status: str  # "backup" | "reread"
    known_count: int
    missing_addrs: list[int]
    conflict_entries: list[dict]
    values: dict[int, int]
    coverage: list[dict]
    dual_source_count: int

    @property
    def page_index(self) -> int:
        return self.page_start // PAGE_SIZE

    @property
    def missing_count(self) -> int:
        return len(self.missing_addrs)

    @property
    def conflict_count(self) -> int:
        return len(self.conflict_entries)

    @property
    def first_problem_address(self) -> int | None:
        candidates: list[int] = list(self.missing_addrs)
        candidates.extend(c["address"] for c in self.conflict_entries)
        return min(candidates) if candidates else None

    @property
    def first_problem_kind(self) -> str | None:
        first = self.first_problem_address
        if first is None:
            return None
        if first in self.missing_addrs:
            return "missing"
        return "conflict"

    def first_problem_message(self) -> str:
        first = self.first_problem_address
        if first is None:
            return "本页 256 字节齐全且同址无冲突，可留作备份"
        offset = first - self.page_start
        if self.first_problem_kind == "missing":
            return (
                f"首个缺失绝对地址 0x{first:04X}（页内偏移 0x{offset:02X}）："
                "两份读回在该地址均无校验通过且地址可确认的数据，需要补读本页"
            )
        entry = next(c for c in self.conflict_entries if c["address"] == first)
        parts = "；".join(
            f"{v['source']} 第 {v['line']} 行={v['value_hex']}" for v in entry["values"]
        )
        return (
            f"首个冲突绝对地址 0x{first:04X}（页内偏移 0x{offset:02X}）："
            f"同址读到不同值（{parts}），需要补读本页确认"
        )

    def to_dict(self) -> dict:
        return {
            "page_start": self.page_start,
            "page_hex": f"0x{self.page_start:04X}",
            "page_index": self.page_index,
            "status": self.status,
            "status_label": "可留作备份" if self.status == "backup" else "需要补读",
            "known_count": self.known_count,
            "missing_count": self.missing_count,
            "conflict_count": self.conflict_count,
            "dual_source_count": self.dual_source_count,
            "fully_cross_checked": self.dual_source_count == PAGE_SIZE,
            "first_problem_address": self.first_problem_address,
            "first_problem_hex": (
                f"0x{self.first_problem_address:04X}"
                if self.first_problem_address is not None
                else None
            ),
            "first_problem_kind": self.first_problem_kind,
            "first_problem_message": self.first_problem_message(),
            "missing_addresses": [f"0x{a:04X}" for a in self.missing_addrs],
            "conflicts": self.conflict_entries,
            "coverage": self.coverage,
        }


@dataclass
class RecoveryReport:
    range_start: int
    range_end: int
    page_count: int
    pages: list[PageReport]
    backup_pages: list[int]
    reread_pages: list[int]
    total_missing: int
    total_conflicts: int
    backup_map: dict[int, int]
    hex_text: str
    hex_bytes: bytes
    hex_size: int
    verify: dict
    clusters: list[dict]

    @property
    def backup_count(self) -> int:
        return len(self.backup_pages)

    @property
    def reread_count(self) -> int:
        return len(self.reread_pages)

    def to_dict(self, download_url: str | None = None) -> dict:
        return {
            "ok": True,
            "range_start": self.range_start,
            "range_start_hex": f"0x{self.range_start:04X}",
            "range_end": self.range_end,
            "range_end_hex": f"0x{self.range_end:04X}",
            "page_count": self.page_count,
            "backup_count": self.backup_count,
            "reread_count": self.reread_count,
            "backup_pages": [f"0x{p:04X}" for p in self.backup_pages],
            "reread_pages": [
                {
                    "page_hex": f"0x{p:04X}",
                    "first_problem_hex": next(
                        (
                            f"0x{pg.first_problem_address:04X}"
                            for pg in self.pages
                            if pg.page_start == p
                        ),
                        None,
                    ),
                    "first_problem_kind": next(
                        (pg.first_problem_kind for pg in self.pages if pg.page_start == p),
                        None,
                    ),
                }
                for p in self.reread_pages
            ],
            "total_missing": self.total_missing,
            "total_conflicts": self.total_conflicts,
            "pages": [p.to_dict() for p in self.pages],
            "hex_size": self.hex_size,
            "hex_line_count": self.hex_text.count("\n") if self.hex_text else 0,
            "verify": self.verify,
            "clusters": self.clusters,
            "download_url": download_url,
        }


def verify_recovery_hex(hex_bytes: bytes, expected: dict[int, int]) -> dict:
    """把生成的恢复 HEX 重新解析回读，逐地址核对地址与值。"""
    if not expected:
        return {
            "ok": True,
            "checked_bytes": 0,
            "parsed_bytes": 0,
            "mismatches": [],
            "note": "所选范围没有可收录页，未生成 HEX",
        }
    image = parse_hex_text(hex_bytes.decode("ascii"), "recovery_backup.hex")
    mismatches: list[dict] = []
    if image.issues:
        for issue in image.issues:
            mismatches.append(
                {
                    "address": None,
                    "address_hex": None,
                    "reason": f"回读 HEX 解析失败：{issue.message}",
                }
            )
    for addr in sorted(expected):
        actual = image.data.get(addr)
        if actual != expected[addr]:
            mismatches.append(
                {
                    "address": addr,
                    "address_hex": f"0x{addr:04X}",
                    "expected": expected[addr],
                    "expected_hex": f"0x{expected[addr]:02X}",
                    "actual": actual,
                    "actual_hex": None if actual is None else f"0x{actual:02X}",
                }
            )
    extra = sorted(set(image.data) - set(expected))
    for addr in extra:
        mismatches.append(
            {
                "address": addr,
                "address_hex": f"0x{addr:04X}",
                "reason": "回读 HEX 含范围外/非所选页地址",
            }
        )
    return {
        "ok": not mismatches,
        "checked_bytes": len(expected),
        "parsed_bytes": len(image.data),
        "mismatches": mismatches,
    }


def analyze_range(
    files: list[RecoveryFile], start_page: int, end_page: int
) -> RecoveryReport:
    """合并两份容错解析结果，对 ``[start_page, end_page]`` 闭区间内每页做备份判定。"""
    evidence: dict[int, list[Observation]] = {}
    source_index = {f.filename: i for i, f in enumerate(files)}
    for rf in files:
        for addr, observations in rf.observations.items():
            evidence.setdefault(addr, []).extend(observations)

    pages: list[PageReport] = []
    backup_pages: list[int] = []
    reread_pages: list[int] = []
    backup_map: dict[int, int] = {}
    total_missing = 0
    total_conflicts = 0

    for page_start in range(start_page, end_page + PAGE_SIZE, PAGE_SIZE):
        values: dict[int, int] = {}
        missing: list[int] = []
        conflict_entries: list[dict] = []
        source_hits: list[set[int]] = [set() for _ in files]
        dual_source_addrs = 0

        for offset in range(PAGE_SIZE):
            addr = page_start + offset
            observations = evidence.get(addr)
            if not observations:
                missing.append(addr)
                continue

            for obs in observations:
                idx = source_index.get(obs.source)
                if idx is not None:
                    source_hits[idx].add(addr)

            distinct_sources = {o.source for o in observations}
            if len(distinct_sources) >= 2:
                dual_source_addrs += 1

            distinct_values = {o.value for o in observations}
            if len(distinct_values) == 1:
                values[addr] = observations[0].value
            else:
                conflict_entries.append(
                    {
                        "address": addr,
                        "address_hex": f"0x{addr:04X}",
                        "values": [o.to_dict() for o in observations],
                    }
                )

        coverage = [
            {
                "filename": f.filename,
                "known_count": len(source_hits[i]),
                "coverage_hex": f"{len(source_hits[i])}/256",
            }
            for i, f in enumerate(files)
        ]

        is_backup = not missing and not conflict_entries
        report_page = PageReport(
            page_start=page_start,
            status="backup" if is_backup else "reread",
            known_count=PAGE_SIZE - len(missing),
            missing_addrs=missing,
            conflict_entries=conflict_entries,
            values=values,
            coverage=coverage,
            dual_source_count=dual_source_addrs,
        )
        pages.append(report_page)

        if is_backup:
            backup_pages.append(page_start)
            backup_map.update(values)
        else:
            reread_pages.append(page_start)
            total_missing += len(missing)
            total_conflicts += len(conflict_entries)

    hex_text = build_hex_text(backup_map) if backup_map else ""
    hex_bytes = hex_text.encode("ascii")
    verify = verify_recovery_hex(hex_bytes, backup_map)

    return RecoveryReport(
        range_start=start_page,
        range_end=end_page,
        page_count=(end_page - start_page) // PAGE_SIZE + 1,
        pages=pages,
        backup_pages=backup_pages,
        reread_pages=reread_pages,
        total_missing=total_missing,
        total_conflicts=total_conflicts,
        backup_map=backup_map,
        hex_text=hex_text,
        hex_bytes=hex_bytes,
        hex_size=len(hex_bytes),
        verify=verify,
        clusters=suggested_clusters(files),
    )
