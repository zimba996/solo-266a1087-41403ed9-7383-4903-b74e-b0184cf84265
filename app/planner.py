"""按绝对地址比对读回档与参数补丁，生成擦除/写入清单并模拟擦写回读。

闪存物理规则（本工具采用的判定模型）：
  * 擦除（页大小 256 B）后整页为 0xFF；
  * 不擦除直接编程时，位只能从 1 变成 0，因此新字节必须满足
    ``(new & ~old) == 0``；
  * 只要同一页内有任意改动字节存在 0→1 的位，就必须先擦整页；
  * 待擦页必须在闪存读回档中完整存在，否则报出第一个缺口地址；
  * 擦页后写回整页目标镜像（补丁字节取新值，其余取读回原值）；
  * 免擦页只写发生变化的字节。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .hexintel import HexImage, Issue, build_hex_text

PAGE_SIZE = 256


@dataclass
class ChangeInfo:
    addr: int
    old: int
    new: int
    patch_line: int | None
    #: 新值中相对旧值由 0 变 1 的位掩码（非 0 即必须擦页）
    up_mask: int
    #: 由 1 变 0 的位掩码
    down_mask: int

    @property
    def erase_required(self) -> bool:
        return self.up_mask != 0

    def to_dict(self) -> dict:
        return {
            "address": self.addr,
            "address_hex": f"0x{self.addr:04X}",
            "old": self.old,
            "old_hex": f"0x{self.old:02X}",
            "new": self.new,
            "new_hex": f"0x{self.new:02X}",
            "patch_line": self.patch_line,
            "up_mask": self.up_mask,
            "up_hex": f"0x{self.up_mask:02X}",
            "down_hex": f"0x{self.down_mask:02X}",
            "erase_required": self.erase_required,
            "page_start": (self.addr >> 8) << 8,
            "page_hex": f"0x{((self.addr >> 8) << 8):04X}",
        }


@dataclass
class PagePlan:
    page_start: int
    kind: str  # "erase" | "inplace"
    changes: list[ChangeInfo]
    write_map: dict[int, int]
    missing: list[int] = field(default_factory=list)

    @property
    def first_gap(self) -> int | None:
        return self.missing[0] if self.missing else None

    @property
    def write_byte_count(self) -> int:
        return len(self.write_map)

    def to_dict(self) -> dict:
        return {
            "page_start": self.page_start,
            "page_hex": f"0x{self.page_start:04X}",
            "kind": self.kind,
            "kind_label": "擦除整页后写回" if self.kind == "erase" else "免擦，只写改动字节",
            "changes": [c.to_dict() for c in self.changes],
            "write_byte_count": self.write_byte_count,
            "missing": self.missing,
            "first_gap": self.first_gap,
            "first_gap_hex": f"0x{self.first_gap:04X}" if self.first_gap is not None else None,
            "missing_count": len(self.missing),
        }


@dataclass
class SimulationReport:
    ok: bool
    checked_bytes: int
    mismatches: list[dict]
    erased_pages: list[int]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "checked_bytes": self.checked_bytes,
            "mismatches": self.mismatches,
            "erased_pages": self.erased_pages,
            "erased_page_hex": [f"0x{p:04X}" for p in self.erased_pages],
        }


@dataclass
class PlanResult:
    ok: bool
    issues: list[Issue]
    readback_name: str
    patch_name: str
    changes: list[ChangeInfo] = field(default_factory=list)
    page_plans: list[PagePlan] = field(default_factory=list)
    erase_pages: list[int] = field(default_factory=list)
    inplace_pages: list[int] = field(default_factory=list)
    write_map: dict[int, int] = field(default_factory=dict)
    hex_text: str = ""
    hex_bytes: bytes = b""
    write_byte_count: int = 0
    hex_size: int = 0
    simulation: SimulationReport | None = None

    def to_view(self, token: str | None = None, download_url: str | None = None) -> dict:
        return {
            "ok": self.ok,
            "readback_name": self.readback_name,
            "patch_name": self.patch_name,
            "errors": [i.to_dict() for i in self.issues],
            "changes": [c.to_dict() for c in self.changes],
            "page_plans": [p.to_dict() for p in self.page_plans],
            "erase_pages": [
                {"address": p, "hex": f"0x{p:04X}"} for p in self.erase_pages
            ],
            "inplace_pages": [
                {"address": p, "hex": f"0x{p:04X}"} for p in self.inplace_pages
            ],
            "write_byte_count": self.write_byte_count,
            "hex_size": self.hex_size,
            "hex_size_kib": round(self.hex_size / 1024, 2),
            "hex_line_count": self.hex_text.count("\n") if self.hex_text else 0,
            "token": token,
            "download_url": download_url,
            "simulation": self.simulation.to_dict() if self.simulation else None,
        }


def simulate_erase_write(
    readback_data: dict[int, int],
    write_map: dict[int, int],
    erase_pages: list[int],
    patch_data: dict[int, int],
) -> SimulationReport:
    """按清单执行：擦页（整页 FF）→ 写入 HEX 数据字节 → 回读比对。

    期望终态：补丁地址取新值，其余读回地址保留原值。
    """
    memory = dict(readback_data)

    for page_start in erase_pages:
        for addr in range(page_start, page_start + PAGE_SIZE):
            memory[addr] = 0xFF

    for addr, value in write_map.items():
        memory[addr] = value

    expected = dict(readback_data)
    expected.update(patch_data)  # 补丁中的字节（含未变化的）以补丁值为准

    mismatches: list[dict] = []
    for addr in sorted(expected):
        actual = memory.get(addr)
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

    return SimulationReport(
        ok=not mismatches,
        checked_bytes=len(expected),
        mismatches=mismatches,
        erased_pages=sorted(erase_pages),
    )


def plan_update(readback: HexImage, patch: HexImage) -> PlanResult:
    """执行完整比对与规划。调用方应先确认两份文件解析无错误。"""
    result = PlanResult(
        ok=False,
        issues=[],
        readback_name=readback.filename,
        patch_name=patch.filename,
    )
    rb = readback.data
    pt = patch.data

    # 1) 按绝对地址比对：补丁每个地址都必须在读回档中有原值。
    missing_issues: list[Issue] = []
    changes: list[ChangeInfo] = []
    for addr in sorted(pt):
        new = pt[addr]
        line_no = patch.data_line.get(addr)
        if addr not in rb:
            missing_issues.append(
                Issue(
                    f"补丁地址 0x{addr:08X}（补丁文件第 {line_no} 行）"
                    f"在闪存读回档「{readback.filename}」中没有对应原值，"
                    "无法按绝对地址比对，请确认读回档覆盖该地址或补丁地址正确",
                    patch.filename,
                    line_no,
                    "missing-original",
                    address=addr,
                )
            )
            continue
        old = rb[addr]
        if old == new:
            continue
        up_mask = new & (~old) & 0xFF
        down_mask = old & (~new) & 0xFF
        changes.append(
            ChangeInfo(
                addr=addr,
                old=old,
                new=new,
                patch_line=line_no,
                up_mask=up_mask,
                down_mask=down_mask,
            )
        )

    result.issues.extend(missing_issues)
    result.changes = changes

    if missing_issues:
        # 缺原值属于硬性语义错误，不再生成清单。
        return result

    # 2) 按 256 字节页分组，判定擦除需求。
    pages: dict[int, list[ChangeInfo]] = {}
    for ch in changes:
        page_start = (ch.addr >> 8) << 8
        pages.setdefault(page_start, []).append(ch)

    write_map: dict[int, int] = {}
    erase_pages: list[int] = []
    inplace_pages: list[int] = []
    page_plans: list[PagePlan] = []
    gap_issues: list[Issue] = []

    for page_start in sorted(pages):
        page_changes = sorted(pages[page_start], key=lambda c: c.addr)
        needs_erase = any(c.erase_required for c in page_changes)

        if needs_erase:
            missing = [
                addr
                for addr in range(page_start, page_start + PAGE_SIZE)
                if addr not in rb
            ]
            if missing:
                first_gap = missing[0]
                gap_issues.append(
                    Issue(
                        f"待擦除页 0x{page_start:04X}（页大小 {PAGE_SIZE} 字节）"
                        f"读回不完整：本页共缺 {len(missing)} 个字节，"
                        f"首个缺口地址为 0x{first_gap:04X}。"
                        "规则要求待擦页必须完整读回后才能生成擦写清单",
                        readback.filename,
                        None,
                        "gap",
                        address=first_gap,
                    )
                )
                page_plans.append(
                    PagePlan(
                        page_start=page_start,
                        kind="erase",
                        changes=page_changes,
                        write_map={},
                        missing=missing,
                    )
                )
                continue

            erase_pages.append(page_start)
            # 擦后整页 FF：写回完整目标页镜像。
            page_target: dict[int, int] = {}
            for addr in range(page_start, page_start + PAGE_SIZE):
                page_target[addr] = pt.get(addr, rb[addr])
            write_map.update(page_target)
            page_plans.append(
                PagePlan(
                    page_start=page_start,
                    kind="erase",
                    changes=page_changes,
                    write_map=page_target,
                )
            )
        else:
            inplace_pages.append(page_start)
            page_write = {c.addr: c.new for c in page_changes}
            write_map.update(page_write)
            page_plans.append(
                PagePlan(
                    page_start=page_start,
                    kind="inplace",
                    changes=page_changes,
                    write_map=page_write,
                )
            )

    result.issues.extend(gap_issues)
    result.page_plans = page_plans
    result.erase_pages = erase_pages
    result.inplace_pages = inplace_pages
    result.write_map = write_map

    if gap_issues:
        return result

    # 3) 生成下载用 Intel HEX 并做模拟擦写回读。
    hex_text = build_hex_text(write_map)
    hex_bytes = hex_text.encode("ascii")
    result.hex_text = hex_text
    result.hex_bytes = hex_bytes
    result.write_byte_count = len(write_map)
    result.hex_size = len(hex_bytes)
    result.simulation = simulate_erase_write(rb, write_map, erase_pages, pt)
    result.ok = result.simulation.ok
    if not result.ok:
        for mm in result.simulation.mismatches:
            result.issues.append(
                Issue(
                    f"模拟回读不一致：地址 {mm['address_hex']} 期望 {mm['expected_hex']}，"
                    f"实际 {mm['actual_hex']}",
                    None,
                    None,
                    "simulation",
                    address=mm["address"],
                )
            )
    return result
