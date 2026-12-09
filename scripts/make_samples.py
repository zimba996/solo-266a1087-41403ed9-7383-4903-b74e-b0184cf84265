#!/usr/bin/env python3
"""生成配包工具内置样例 Intel HEX 文件（仅 00/01/04 记录）。

运行：python3 scripts/make_samples.py
输出：samples/*.hex

配包场景：
  cross64    跨 64 KiB 边界（04 记录切换高 16 位），成功配包，含擦页/免擦页
  truncated  补丁尾部被切断（声明长度与实际不符且无 EOF）
  gap        待擦页 0x0000 读回缺 0x0040..0x007F，首个缺口 0x0040
  checksum   补丁某行校验和故意写错
  overlap    读回档两条数据记录地址区间重叠

读回恢复场景（两份都不完整的读回档，容错合并）：
  recovery_a_readback.hex / recovery_b_readback.hex
             互补覆盖 + 坏校验数据行 + 损坏 04 + 不明类型 02 坏行 + 尾部截断
             + 两处同址冲突 + 一处真实缺口；预期 5 页可备份、3 页需补读。
"""
from __future__ import annotations

from pathlib import Path

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"
CHUNK = 32


def record_line(addr16: int, rtype: int, payload: bytes) -> str:
    body = bytes([len(payload), (addr16 >> 8) & 0xFF, addr16 & 0xFF, rtype]) + payload
    cksum = (-sum(body)) & 0xFF
    return ":" + body.hex().upper() + f"{cksum:02X}"


def eof_line() -> str:
    return record_line(0, 0x01, b"")


def encode_image(image: dict[int, int], chunk: int = CHUNK) -> str:
    """把绝对地址镜像编码为 HEX；跨 64 KiB 自动插 04。"""
    lines: list[str] = []
    current_upper = 0
    addrs = sorted(image)
    i = 0
    while i < len(addrs):
        start = addrs[i]
        upper = start >> 16
        if upper != current_upper:
            lines.append(record_line(0, 0x04, upper.to_bytes(2, "big")))
            current_upper = upper
        low = start & 0xFFFF
        cap = min(chunk, 0x10000 - low)
        chunk_addrs: list[int] = []
        j = i
        while j < len(addrs) and len(chunk_addrs) < cap:
            if addrs[j] != start + len(chunk_addrs):
                break
            chunk_addrs.append(addrs[j])
            j += 1
        payload = bytes(image[a] for a in chunk_addrs)
        lines.append(record_line(low, 0x00, payload))
        i = j
    lines.append(eof_line())
    return "\n".join(lines) + "\n"


def page_pattern(page_start: int) -> dict[int, int]:
    """整页填充：页内偏移即字节值（0x00..0xFF）。"""
    return {page_start + off: off for off in range(256)}


def write_sample(name: str, content: str) -> Path:
    path = SAMPLES_DIR / name
    path.write_text(content, encoding="ascii", newline="\n")
    print(f"wrote {path.relative_to(SAMPLES_DIR.parent)}  ({len(content.encode('ascii'))} bytes, {content.count(chr(10))} lines)")
    return path


def build_cross64() -> None:
    rb: dict[int, int] = {}
    # 页 0x0000：模式填充，0x0010 特意为 0x12（补丁 -> 0x34，含 0→1 位）
    rb.update(page_pattern(0x0000))
    rb[0x0010] = 0x12
    # 页 0x0100：0x0100/0x0101 改为 0xF0/0x0F，补丁只清位 -> 免擦
    rb.update(page_pattern(0x0100))
    rb[0x0100] = 0xF0
    rb[0x0101] = 0x0F
    # 页 0x00FF（地址 0xFF00..0xFFFF，紧贴 64 KiB 顶端）
    rb.update(page_pattern(0xFF00))
    rb[0xFFF4] = 0x00
    rb[0xFFF6] = 0x80
    # 页 0x0100（绝对地址 0x10000..0x100FF，需 04 记录 upper=1）
    rb.update(page_pattern(0x10000))
    rb[0x10008] = 0xAA
    rb[0x10009] = 0x00

    patch = {
        0x0010: 0x34,   # 0x12 -> 0x34：0x24 掩码 0→1，擦 0x0000 页
        0x0100: 0xC0,   # 0xF0 -> 0xC0：仅 1→0，免擦
        0x0101: 0x07,   # 0x0F -> 0x07：仅 1→0，免擦
        0xFFF4: 0x01,   # 0x00 -> 0x01：0→1，擦 0xFF00 页
        0xFFF6: 0x81,   # 0x80 -> 0x81：bit0 0→1，擦 0xFF00 页
        0x10008: 0x55,  # 0xAA -> 0x55：双向位变化，擦 0x10000 页
        0x10009: 0x7F,  # 0x00 -> 0x7F：0→1，擦 0x10000 页
    }
    write_sample("cross64_readback.hex", encode_image(rb))
    write_sample("cross64_patch.hex", encode_image(patch, chunk=16))


def build_truncated() -> None:
    rb = {0x0000 + i: i for i in range(16)}  # 一行 16 字节数据
    write_sample("truncated_readback.hex", encode_image(rb, chunk=16))

    # 补丁：前两行完整，最后一行声明 8 字节但只写了 4 个数据十六进制字符，
    # 且没有校验字节、没有 EOF —— 典型尾部截断。
    lines = [
        record_line(0x0010, 0x00, bytes([0x34])),
        record_line(0x0000, 0x00, bytes(range(0x11, 0x21))),
        ":08002000AABB",  # 声明 LL=08，实际正文被切断
    ]
    content = "\n".join(lines)  # 末尾无换行，模拟文件被齐根切断
    write_sample("truncated_patch.hex", content)


def build_gap() -> None:
    rb: dict[int, int] = {}
    # 0x0000..0x003F 完整（2 条 32B 记录）
    rb.update({0x0000 + off: off for off in range(0x00, 0x40)})
    # 0x0040..0x007F 整段缺失 -> 首个缺口 0x0040
    # 0x0080..0x00FF 完整（4 条 32B 记录）
    rb.update({0x0080 + off: (0x80 + off) & 0xFF for off in range(0x80)})
    # 补丁把 0x0010 从 0x10 改成 0x34，触发 0x0000 页擦除
    patch = {0x0010: 0x34}
    write_sample("gap_readback.hex", encode_image(rb))
    write_sample("gap_patch.hex", encode_image(patch, chunk=16))


def build_checksum() -> None:
    rb = {0x0000 + i: i for i in range(16)}
    write_sample("checksum_readback.hex", encode_image(rb, chunk=16))

    good_line = record_line(0x0000, 0x00, bytes([0x01]))  # :0100000001FE
    bad_record = record_line(0x0010, 0x00, bytes([0x34]))
    # 故意把校验和末位改掉（正确应为 BB）
    bad_line = bad_record[:-2] + ("00" if bad_record[-2:] != "00" else "01")
    content = "\n".join([good_line, bad_line, eof_line()]) + "\n"
    write_sample("checksum_patch.hex", content)


def build_overlap() -> None:
    # 第 1 行覆盖 0x0000..0x000F
    line1 = record_line(0x0000, 0x00, bytes(range(16)))
    # 第 2 行覆盖 0x0008..0x0009，与第 1 行重叠
    line2 = record_line(0x0008, 0x00, bytes([0xDE, 0xAD]))
    content = "\n".join([line1, line2, eof_line()]) + "\n"
    write_sample("overlap_readback.hex", content)
    patch = {0x0000: 0x01}
    write_sample("overlap_patch.hex", encode_image(patch, chunk=16))


# ---------------------------------------------------------------------------
# 读回恢复样例：两份不完整读回，互相补全，并植入各类坏行/冲突/缺口
# ---------------------------------------------------------------------------

RECOVERY_PAGES = [0x0000, 0x0100, 0x0200, 0x0300, 0x0400, 0x0500, 0x10000, 0x10100]


def recovery_golden(addr: int) -> int:
    """确定性闪存内容：地址线性混合，保证各地址值可核对。"""
    return (addr * 31 + 7) & 0xFF


def dline(abs_start: int, payload: bytes) -> str:
    """构造一条 00 数据记录（调用方保证载荷不跨 64 KiB）。"""
    return record_line(abs_start & 0xFFFF, 0x00, payload)


def page_lines(page_start: int, values: dict[int, int], chunk: int = 32) -> list[str]:
    """整页（256 B）按 chunk 切分为正确校验的 00 记录。"""
    lines = []
    for off in range(0, 256, chunk):
        payload = bytes(values[page_start + off + i] for i in range(min(chunk, 256 - off)))
        lines.append(dline(page_start + off, payload))
    return lines


def slice_lines(start: int, end: int, values: dict[int, int], chunk: int = 32) -> list[str]:
    """[start, end) 连续区间的 00 记录（不跨 64 KiB 时使用）。"""
    lines = []
    addr = start
    while addr < end:
        take = min(chunk, end - addr, 0x10000 - (addr & 0xFFFF))
        payload = bytes(values[addr + i] for i in range(take))
        lines.append(dline(addr, payload))
        addr += take
    return lines


def tamper_checksum(line: str) -> str:
    """把一条合法记录的校验字节改成另一个值（其余不动）。"""
    bad = line[:-2] + ("00" if line[-2:] != "00" else "01")
    assert bad != line
    return bad


def build_recovery() -> None:
    golden = {a: recovery_golden(a) for ps in RECOVERY_PAGES for a in range(ps, ps + 256)}
    # B 档两处“真实读冲突”（同址合法记录但值不同）
    b_values = dict(golden)
    b_values[0x0110] = 0x00   # golden 为 0xF7
    b_values[0x10190] = 0xFF  # golden 为 0x77

    # ---- A 档：低地址簇 + 高地址两页，含坏校验行/损坏 04/ basis 盲区/尾截断 ----
    a: list[str] = []
    a.append(record_line(0, 0x04, (0).to_bytes(2, "big")))          # 有效 04 upper=0
    a += page_lines(0x0000, golden)                                  # P0 完整
    a += page_lines(0x0100, golden)                                  # P1 完整（与 B 冲突在 B 侧）
    # P2：首条 32B 记录校验和被改坏 -> 0x0200..0x021F 不被 A 采用
    a.append(tamper_checksum(page_lines(0x0200, golden)[0]))
    a += slice_lines(0x0220, 0x0300, golden)                         # P2 其余 224 B
    # P3：只有前 64 B（0x0300..0x033F），后半由 B 补
    a += slice_lines(0x0300, 0x0340, golden)
    # 损坏的 04（声明 upper=1 但校验字节被改）-> 高地址依据失效
    a.append(tamper_checksum(record_line(0, 0x04, (1).to_bytes(2, "big"))))
    # 盲区中的 4 条数据（行地址 0x0400..0x047F）：在遇到有效 04 前不得采用
    a += slice_lines(0x0400, 0x0480, golden)
    # 下一条有效 04（upper=0）重新建立依据
    a.append(record_line(0, 0x04, (0).to_bytes(2, "big")))
    # P4 仅确认后半 0x0480..0x04FF
    a += slice_lines(0x0480, 0x0500, golden)
    # P5 仅前 64 B：0x0500..0x053F
    a += slice_lines(0x0500, 0x0540, golden)
    # 切到高 64 KiB 段
    a.append(record_line(0, 0x04, (1).to_bytes(2, "big")))
    a += page_lines(0x10000, golden)                                 # P6 完整
    a += page_lines(0x10100, golden)                                # P7 完整
    # 尾部截断行：声明 32 B 数据（0x10200 起），只写了 2 字节且无校验/EOF
    a.append(":20020000AABBCCDD")
    write_sample("recovery_a_readback.hex", "\n".join(a))  # 末尾无换行，齐根截断

    # ---- B 档：互补覆盖，含不明类型 02 坏行 + 盲区 + 两处冲突 ----
    b: list[str] = []
    b.append(record_line(0, 0x04, (0).to_bytes(2, "big")))
    b += page_lines(0x0000, golden)                                  # P0 与 A 完全一致
    b += page_lines(0x0100, b_values)                                # P1：0x0110 冲突
    b += page_lines(0x0200, golden)                                  # P2 整页补 A 的坏行空洞
    b += slice_lines(0x0340, 0x0400, golden)                         # P3 后半 192 B
    b += page_lines(0x0400, golden)                                  # P4 整页（含 A 盲区）
    b += slice_lines(0x0580, 0x05C0, golden)                         # P5 后段 64 B
    b.append(record_line(0, 0x04, (1).to_bytes(2, "big")))
    b += slice_lines(0x10000, 0x10080, golden)                       # P6 前 128 B
    # 类型 02（扩展段地址）对本工具是类型不明坏行，校验和虽正确也动摇依据
    b.append(record_line(0x0000, 0x02, b"\x00\x00"))                # :020000020000FC
    # 盲区数据 0x10080..0x100FF（到下一条有效 04 前不采用）
    b += slice_lines(0x10080, 0x10100, golden)
    # 有效 04 恢复依据
    b.append(record_line(0, 0x04, (1).to_bytes(2, "big")))
    # P7 后半 0x10180..0x101FF，其中 0x10190 与 A 冲突
    b += slice_lines(0x10180, 0x10200, b_values)
    b.append(eof_line())
    write_sample("recovery_b_readback.hex", "\n".join(b) + "\n")


def main() -> None:
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    build_cross64()
    build_truncated()
    build_gap()
    build_checksum()
    build_overlap()
    build_recovery()
    print(f"\n所有样例已生成到 {SAMPLES_DIR}")


if __name__ == "__main__":
    main()
