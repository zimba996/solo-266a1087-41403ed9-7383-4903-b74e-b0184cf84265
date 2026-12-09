"""规划器：地址比对、擦页判定、缺口、清单与模拟回读测试。"""
from pathlib import Path

from app.hexintel import build_hex_text, parse_hex_text
from app.planner import PAGE_SIZE, plan_update, simulate_erase_write

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def parse_pair(key: str):
    rb = parse_hex_text(
        (SAMPLES / f"{key}_readback.hex").read_text(), f"{key}_readback.hex"
    )
    pt = parse_hex_text(
        (SAMPLES / f"{key}_patch.hex").read_text(), f"{key}_patch.hex"
    )
    assert rb.ok and pt.ok
    return rb, pt


def test_cross64_plan_pages_counts_and_simulation():
    rb, pt = parse_pair("cross64")
    plan = plan_update(rb, pt)
    assert plan.ok
    assert plan.erase_pages == [0x0000, 0xFF00, 0x10000]
    assert plan.inplace_pages == [0x0100]
    # 3 个擦页各 256 B + 免擦页 2 个改动字节
    assert plan.write_byte_count == 3 * PAGE_SIZE + 2 == 770
    assert len(plan.hex_bytes) == plan.hex_size
    assert plan.simulation is not None and plan.simulation.ok
    assert plan.simulation.checked_bytes == 1024

    by_page = {p.page_start: p for p in plan.page_plans}
    erase0 = by_page[0x0000]
    assert erase0.kind == "erase" and erase0.write_byte_count == 256
    assert erase0.write_map[0x0010] == 0x34
    assert erase0.write_map[0x0000] == rb.data[0x0000]  # 其余保留原值
    inplace = by_page[0x0100]
    assert inplace.kind == "inplace"
    assert inplace.write_map == {0x0100: 0xC0, 0x0101: 0x07}

    # 跨 64K 页的补丁值进入整页镜像
    assert by_page[0x10000].write_map[0x10008] == 0x55
    assert by_page[0x10000].write_map[0x10009] == 0x7F


def test_gap_sample_reports_first_gap_address():
    rb, pt = parse_pair("gap")
    plan = plan_update(rb, pt)
    assert not plan.ok
    gap = [i for i in plan.issues if i.kind == "gap"]
    assert len(gap) == 1
    assert gap[0].address == 0x0040
    assert "首个缺口地址为 0x0040" in gap[0].message
    assert "64 个字节" in gap[0].message
    assert plan.hex_bytes == b""


def test_missing_patch_original_reports_address():
    # 读回只有 0x0000 页的一个字节；补丁指向 0x2000（无原值）
    rb_text = build_hex_text({0x0000: 0x10})
    pt_text = build_hex_text({0x2000: 0x01})
    rb = parse_hex_text(rb_text, "rb.hex")
    pt = parse_hex_text(pt_text, "patch.hex")
    plan = plan_update(rb, pt)
    assert not plan.ok
    miss = [i for i in plan.issues if i.kind == "missing-original"]
    assert len(miss) == 1 and miss[0].address == 0x2000
    assert plan.hex_bytes == b""


def test_bit_direction_erase_vs_inplace():
    # 同一读回镜像：页 0x0000 的改动含 0→1（必须擦）；页 0x0100 只清位（免擦）
    rb_map = {a: (a & 0xFF) for a in range(0x0000, 0x0200)}  # 两整页模式
    rb_map[0x0100] = 0xF0  # 让 0x0100 -> 0xC0 成为纯 1→0 改动
    patch_map = {
        0x0010: 0x34,   # 原值 0x10 -> 0x34，有 0→1
        0x0100: 0xC0,   # 原值 0xF0 -> 0xC0，仅清位
    }
    rb = parse_hex_text(build_hex_text(rb_map), "rb.hex")
    pt = parse_hex_text(build_hex_text(patch_map), "patch.hex")
    plan = plan_update(rb, pt)
    assert plan.ok, [i.message for i in plan.issues]
    assert plan.erase_pages == [0x0000]
    assert plan.inplace_pages == [0x0100]
    assert plan.write_map[0x0100] == 0xC0
    assert 0x0101 not in plan.write_map  # 未改字节不进免擦写入
    assert plan.simulation.ok


def test_unchanged_patch_produces_zero_writes_but_valid():
    rb_map = {a: (a * 13) & 0xFF for a in range(0x0000, 0x0100)}
    rb = parse_hex_text(build_hex_text(rb_map), "rb.hex")
    pt = parse_hex_text(build_hex_text({0x0010: rb_map[0x0010]}), "patch.hex")
    plan = plan_update(rb, pt)
    assert plan.ok
    assert plan.changes == []
    assert plan.write_byte_count == 0
    assert plan.hex_text.endswith(":00000001FF\n")
    assert plan.simulation.ok


def test_simulator_detects_mismatch():
    rb = {0x0000: 0x00, 0x0001: 0xAA}
    report = simulate_erase_write(rb, {0x0000: 0x01}, [], {0x0000: 0x01})
    assert report.ok
    # 人为写错写入值 -> 回读必须抓到
    bad = simulate_erase_write(rb, {0x0000: 0x02}, [], {0x0000: 0x01})
    assert not bad.ok and bad.mismatches[0]["address"] == 0x0000


def test_erase_then_full_rewrite_preserves_neighbor_bytes():
    # 整页模式镜像，仅改 0x0080 一个参数（0x00 -> 0xFF 需要擦）
    rb_map = {p: p & 0xFF for p in range(0x0000, 0x0100)}
    rb_map[0x0080] = 0x00
    rb = parse_hex_text(build_hex_text(rb_map), "rb.hex")
    pt = parse_hex_text(build_hex_text({0x0080: 0xFF}), "patch.hex")
    plan = plan_update(rb, pt)
    assert plan.ok and plan.erase_pages == [0x0000]
    # 写入清单覆盖整页 256 字节
    assert len(plan.write_map) == 256
    # 独立复核终态
    mem = dict(rb_map)
    for a in range(0, 256):
        mem[a] = 0xFF
    mem.update(plan.write_map)
    for a in range(0, 256):
        expected = 0xFF if a == 0x0080 else rb_map[a]
        assert mem[a] == expected
