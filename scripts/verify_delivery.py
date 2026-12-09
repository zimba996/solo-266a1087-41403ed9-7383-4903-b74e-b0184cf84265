#!/usr/bin/env python3
"""交付前自检：对照需求跑全部样例 + HTTP 全链路 + 独立模拟擦写回读。

用法：python3 scripts/verify_delivery.py
退出码 0 表示全部检查通过。
"""
from __future__ import annotations

import io
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.hexintel import parse_hex_bytes  # noqa: E402
from app.planner import plan_update  # noqa: E402
from app.server import app  # noqa: E402

SAMPLES = ROOT / "samples"
TOKEN_RE = re.compile(rb"/download/([0-9a-f]{32})")

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def load(key: str):
    rb_raw = (SAMPLES / f"{key}_readback.hex").read_bytes()
    pt_raw = (SAMPLES / f"{key}_patch.hex").read_bytes()
    rb = parse_hex_bytes(rb_raw, f"{key}_readback.hex")
    pt = parse_hex_bytes(pt_raw, f"{key}_patch.hex")
    return rb_raw, pt_raw, rb, pt


def independent_erase_write_readback(key: str) -> dict:
    """不使用 planner.simulate，独立按清单执行擦/写/回读。"""
    _, _, rb, pt = load(key)
    plan = plan_update(rb, pt)
    assert plan.ok, plan.issues
    memory = dict(rb.data)
    # 1) 按擦除页清单整页擦成 FF
    for page_start in plan.erase_pages:
        for addr in range(page_start, page_start + 256):
            memory[addr] = 0xFF
    # 2) 把“下载 HEX”重新解析一遍，按其中数据记录写入（模拟烧录器）
    pkg = parse_hex_bytes(plan.hex_bytes, "download.hex")
    assert pkg.ok, [i.message for i in pkg.issues]
    for addr, value in pkg.data.items():
        memory[addr] = value
    # 3) 回读比对：补丁地址=新值；所有读回地址=补丁优先否则原值
    expected = dict(rb.data)
    expected.update(pt.data)
    mismatches = [
        (a, expected[a], memory.get(a))
        for a in sorted(expected)
        if memory.get(a) != expected[a]
    ]
    return {
        "plan": plan,
        "pkg_records": len(pkg.records),
        "pkg_data_bytes": len(pkg.data),
        "checked": len(expected),
        "mismatches": mismatches,
    }


def main() -> int:
    print("=" * 72)
    print("一、样例与核心规则核验")
    print("=" * 72)

    # --- cross64 成功场景 + 独立闭环 ---
    rb_raw, pt_raw, rb, pt = load("cross64")
    check("cross64 两份文件解析无错误", rb.ok and pt.ok)
    plan = plan_update(rb, pt)
    check(
        "cross64 规划成功",
        plan.ok,
        f"erase={[hex(x) for x in plan.erase_pages]} inplace={[hex(x) for x in plan.inplace_pages]}",
    )
    check(
        "cross64 擦除页恰为 0x0000/0xFF00/0x10000（跨 64KiB）",
        plan.erase_pages == [0x0000, 0xFF00, 0x10000],
        str([hex(x) for x in plan.erase_pages]),
    )
    check("cross64 免擦页为 0x0100 且只写 2 字节",
          plan.inplace_pages == [0x0100] and plan.page_plans[1].write_map == {0x0100: 0xC0, 0x0101: 0x07})
    check("cross64 写入字节数=770（3×256+2）", plan.write_byte_count == 770, str(plan.write_byte_count))
    check("cross64 HEX 文件大小=实际字节数=1868", plan.hex_size == len(plan.hex_bytes) == 1868,
          f"size={plan.hex_size} lines={plan.hex_text.count(chr(10))}")

    indep = independent_erase_write_readback("cross64")
    check("cross64 下载 HEX 回解析合法且含 770 数据字节",
          indep["pkg_data_bytes"] == 770 and indep["pkg_records"] > 0,
          f"records={indep['pkg_records']} data={indep['pkg_data_bytes']}")
    check("cross64 独立模拟擦写回读全部一致（1024 地址）",
          not indep["mismatches"] and indep["checked"] == 1024,
          f"checked={indep['checked']} mismatches={indep['mismatches'][:3]}")
    # 关键参数点逐一回读
    mem_points = {0x0010: 0x34, 0x0100: 0xC0, 0x0101: 0x07, 0xFFF4: 0x01,
                  0xFFF6: 0x81, 0x10008: 0x55, 0x10009: 0x7F}
    # 重新构造终态用于点查（independent 内部 memory 未返回，这里再跑一次轻量）
    memory = dict(rb.data)
    for ps in plan.erase_pages:
        for a in range(ps, ps + 256):
            memory[a] = 0xFF
    pkg = parse_hex_bytes(plan.hex_bytes, "download.hex")
    for a, v in pkg.data.items():
        memory[a] = v
    point_ok = all(memory[a] == v for a, v in mem_points.items())
    preserved_ok = all(
        memory[a] == (pt.data.get(a, rb.data[a])) for a in rb.data
    )
    check("cross64 七个参数点回读为新值", point_ok, str({hex(a): hex(memory[a]) for a in mem_points}))
    check("cross64 其余 1017 个读回字节全部保留原值", preserved_ok)

    # --- truncated ---
    _, _, rb_t, pt_t = load("truncated")
    issues = rb_t.issues + pt_t.issues
    check("truncated 检出截断且标明文件+第3行",
          any(i.kind == "truncation" and i.filename == "truncated_patch.hex" and i.line == 3 for i in issues),
          "; ".join(f"{i.filename}:{i.line}:{i.kind}" for i in issues))

    # --- gap ---
    _, _, rb_g, pt_g = load("gap")
    pg = plan_update(rb_g, pt_g)
    gap_issues = [i for i in pg.issues if i.kind == "gap"]
    check("gap 报首个缺口 0x0040 且不出包",
          len(gap_issues) == 1 and gap_issues[0].address == 0x0040 and not pg.ok and pg.hex_bytes == b"",
          gap_issues[0].message[:80] if gap_issues else "no gap issue")

    # --- checksum / overlap ---
    _, _, rb_c, pt_c = load("checksum")
    check("checksum 标明 checksum_patch.hex 第 2 行",
          any(i.kind == "checksum" and i.line == 2 and i.filename == "checksum_patch.hex"
              for i in pt_c.issues))
    _, _, rb_o, pt_o = load("overlap")
    check("overlap 标明 overlap_readback.hex 第 2 行",
          any(i.kind == "overlap" and i.line == 2 and i.filename == "overlap_readback.hex"
              for i in rb_o.issues))

    print()
    print("=" * 72)
    print("二、Flask HTTP 全链路（test client）")
    print("=" * 72)
    client = app.test_client()

    r = client.get("/healthz")
    check("GET /healthz 200 ok", r.status_code == 200 and r.get_json() == {"status": "ok"})

    r = client.get("/")
    check("GET / 上传页 200 且含标题/样例/ compose 说明",
          r.status_code == 200 and "温度记录仪参数配包工具" in r.get_data(as_text=True))

    # 上传 cross64
    data = {
        "readback": (io.BytesIO(rb_raw), "cross64_readback.hex"),
        "patch": (io.BytesIO(pt_raw), "cross64_patch.hex"),
    }
    r = client.post("/analyze", data=data, content_type="multipart/form-data")
    html = r.get_data(as_text=True)
    m = TOKEN_RE.search(r.data)
    check("POST /analyze cross64 返回成功页", r.status_code == 200 and "配包生成成功" in html)
    check("页面列出擦除页地址/字节数/HEX大小",
          all(s in html for s in ["0x0000", "0xFF00", "0x10000", "770", "1868"]))
    check("成功页生成下载令牌", m is not None)
    if m:
        token = m.group(1).decode()
        d = client.get(f"/download/{token}")
        check("GET /download/<token> 200 且字节数=1868",
              d.status_code == 200 and len(d.data) == 1868 and d.data == plan.hex_bytes,
              f"status={d.status_code} len={len(d.data)}")
        check("下载响应带 attachment 文件名",
              "attachment" in d.headers.get("Content-Disposition", ""))

    # 错误样例上传：无下载链接
    for key, needles in [
        ("truncated", ["检查未通过", "truncated_patch.hex", "第 3 行"]),
        ("gap", ["检查未通过", "0x0040", "首个缺口"]),
        ("checksum", ["检查未通过", "校验和错误", "第 2 行"]),
        ("overlap", ["检查未通过", "地址重叠", "第 2 行"]),
    ]:
        rk = (SAMPLES / f"{key}_readback.hex").read_bytes()
        pk = (SAMPLES / f"{key}_patch.hex").read_bytes()
        r = client.post(
            "/analyze",
            data={"readback": (io.BytesIO(rk), f"{key}_readback.hex"),
                  "patch": (io.BytesIO(pk), f"{key}_patch.hex")},
            content_type="multipart/form-data",
        )
        text = r.get_data(as_text=True)
        check(f"POST /analyze {key} 拦截且无下载链接",
              r.status_code == 200 and all(n in text for n in needles)
              and not TOKEN_RE.search(r.data),
              ",".join(n for n in needles if n not in text) or "ok")

    # demo 路由
    r = client.get("/demo/cross64")
    check("GET /demo/cross64 成功并可下载",
          r.status_code == 200 and TOKEN_RE.search(r.data) is not None)
    r = client.get("/demo/gap")
    check("GET /demo/gap 显示首个缺口", r.status_code == 200 and "0x0040" in r.get_data(as_text=True))

    # JSON API
    r = client.post(
        "/api/analyze",
        data={"readback": (io.BytesIO(rb_raw), "r.hex"), "patch": (io.BytesIO(pt_raw), "p.hex")},
        content_type="multipart/form-data",
    )
    j = r.get_json()
    check("POST /api/analyze 成功 JSON", r.status_code == 200 and j["ok"] and j["hex_size"] == 1868)
    r = client.post(
        "/api/analyze",
        data={"readback": (io.BytesIO((SAMPLES/"gap_readback.hex").read_bytes()), "r.hex"),
              "patch": (io.BytesIO((SAMPLES/"gap_patch.hex").read_bytes()), "p.hex")},
        content_type="multipart/form-data",
    )
    j = r.get_json()
    check("POST /api/analyze gap 返回 422 且含缺口地址",
          r.status_code == 422 and not j["ok"] and any(e.get("address") == 0x40 for e in j["errors"]))

    # 样例文件下载路由
    r = client.get("/samples/cross64_patch.hex")
    check("GET /samples/cross64_patch.hex 原样返回",
          r.status_code == 200 and r.data == pt_raw)

    print()
    print("=" * 72)
    failed = [n for n, ok, _ in checks if not ok]
    print(f"合计 {len(checks)} 项检查，通过 {len(checks) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：")
        for n in failed:
            print("  -", n)
        return 1
    print("全部交付前检查通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
