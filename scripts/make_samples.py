#!/usr/bin/env python3
"""生成配包工具内置样例 Intel HEX 文件（仅 00/01/04 记录）。

运行：python3 scripts/make_samples.py
输出：samples/*.hex

场景：
  cross64    跨 64 KiB 边界（04 记录切换高 16 位），成功配包，含擦页/免擦页
  truncated  补丁尾部被切断（声明长度与实际不符且无 EOF）
  gap        待擦页 0x0000 读回缺 0x0040..0x007F，首个缺口 0x0040
  checksum   补丁某行校验和故意写错
  overlap    读回档两条数据记录地址区间重叠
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


def main() -> None:
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    build_cross64()
    build_truncated()
    build_gap()
    build_checksum()
    build_overlap()
    print(f"\n所有样例已生成到 {SAMPLES_DIR}")


if __name__ == "__main__":
    main()
