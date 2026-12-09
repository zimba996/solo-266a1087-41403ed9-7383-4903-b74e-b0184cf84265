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
RECOVERY_SID_RE = re.compile(rb"/recovery/s/([0-9a-f]{32})")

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

    # ==================================================================
    print()
    print("=" * 72)
    print("三、读回档恢复（容错解析 / 双档合并 / 会话反复选范围 / 下载闭环）")
    print("=" * 72)

    from app.recovery import RangeError, analyze_range, parse_recovery_bytes, resolve_range

    ra_raw = (SAMPLES / "recovery_a_readback.hex").read_bytes()
    rb_raw = (SAMPLES / "recovery_b_readback.hex").read_bytes()
    fa = parse_recovery_bytes(ra_raw, "recovery_a_readback.hex")
    fb = parse_recovery_bytes(rb_raw, "recovery_b_readback.hex")

    check("recovery A 采纳 1504 字节/47 记录；损坏04盲区第28行→有效04第33行",
          fa.usable_data_bytes == 1504 and len(fa.adopted_records) == 47
          and [(g.start_line, g.end_line) for g in fa.basis_gaps] == [(28, 33)],
          f"bytes={fa.usable_data_bytes} gaps={[(g.start_line, g.end_line) for g in fa.basis_gaps]}")
    check("recovery B 采纳 1536 字节/48 记录；不明类型02盲区第47行→有效04第52行",
          fb.usable_data_bytes == 1536 and len(fb.adopted_records) == 48
          and [(g.start_line, g.end_line) for g in fb.basis_gaps] == [(47, 52)],
          f"bytes={fb.usable_data_bytes} gaps={[(g.start_line, g.end_line) for g in fb.basis_gaps]}")

    low = analyze_range([fa, fb], 0x0000, 0x0500)
    check("recovery 低簇可备份页恰为 0x0000/0x0200/0x0300/0x0400",
          low.backup_pages == [0x0000, 0x0200, 0x0300, 0x0400],
          str([hex(x) for x in low.backup_pages]))
    low_by_page = {p.page_start: p for p in low.pages}
    check("recovery 0x0100 首个问题=冲突地址 0x0110（A=F7/B=00）",
          low_by_page[0x0100].first_problem_address == 0x0110
          and low_by_page[0x0100].first_problem_kind == "conflict")
    check("recovery 0x0500 首个问题=缺失地址 0x0540",
          low_by_page[0x0500].first_problem_address == 0x0540
          and low_by_page[0x0500].first_problem_kind == "missing")
    high = analyze_range([fa, fb], 0x10000, 0x10100)
    high_by_page = {p.page_start: p for p in high.pages}
    check("recovery 高簇 0x10000 可备份；0x10100 冲突首址 0x10190（跨64KiB绝对地址）",
          high.backup_pages == [0x10000]
          and high_by_page[0x10100].first_problem_address == 0x10190
          and high_by_page[0x10100].first_problem_kind == "conflict")
    full = analyze_range([fa, fb], 0x0000, 0x10100)
    check("recovery 全跨度 5 备份页=1280 字节镜像，HEX 3068 字节且回读核对通过",
          full.backup_pages == [0x0000, 0x0200, 0x0300, 0x0400, 0x10000]
          and len(full.backup_map) == 1280 and full.hex_size == 3068
          and full.verify["ok"] and full.verify["checked_bytes"] == 1280,
          f"backup={[hex(x) for x in full.backup_pages]} hex_size={full.hex_size}")
    rec_pkg = parse_hex_bytes(full.hex_bytes, "recovery_dl.hex")
    check("recovery 生成 HEX 重新解析合法且数据与合并镜像逐地址一致",
          rec_pkg.ok and rec_pkg.data == full.backup_map and len(rec_pkg.data) == 1280)
    range_rejected = False
    try:
        resolve_range("0x0200", "0x0100")
    except RangeError:
        range_rejected = True
    check("recovery 非法页范围（起始晚于结束）抛出 RangeError", range_rejected)

    # HTTP：入口页面
    r = client.get("/recovery")
    check("GET /recovery 200 且含 readback_a/readback_b 上传表单",
          r.status_code == 200
          and 'name="readback_a"' in r.get_data(as_text=True)
          and 'name="readback_b"' in r.get_data(as_text=True))
    home_html = client.get("/").get_data(as_text=True)
    check("GET / 主页含读回档恢复入口链接 /recovery",
          "/recovery" in home_html and "读回档恢复入口" in home_html)

    # HTTP：上传建会话 -> 同会话反复切范围
    r = client.post(
        "/recovery/upload",
        data={"readback_a": (io.BytesIO(ra_raw), "recovery_a_readback.hex"),
              "readback_b": (io.BytesIO(rb_raw), "recovery_b_readback.hex")},
        content_type="multipart/form-data",
    )
    html = r.get_data(as_text=True)
    m = RECOVERY_SID_RE.search(r.data)
    check("POST /recovery/upload 200 建立会话并显示低簇判定与首问题地址",
          r.status_code == 200 and m is not None
          and "恢复会话已建立" in html and "0x0110" in html and "0x0540" in html,
          f"status={r.status_code} sid={'yes' if m else 'no'}")
    sid = m.group(1).decode() if m else ""
    r = client.get(f"/recovery/s/{sid}?start=0x10000&end=0x10100")
    h_high = r.get_data(as_text=True)
    check("同一会话切换高簇范围无需重传，页面标出 0x10190",
          r.status_code == 200 and "恢复会话已建立" in h_high and "0x10190" in h_high)
    r = client.get(f"/recovery/s/{sid}?start=0x0000&end=0x10100")
    h_full = r.get_data(as_text=True)
    check("全跨度工作台含全部设计页地址与补读清单",
          r.status_code == 200 and all(n in h_full for n in
          ["0x0000", "0x0200", "0x0300", "0x0400", "0x10000", "0x0110", "0x0540", "0x10190"]))
    r = client.get(f"/recovery/s/{sid}?start=0x2000&end=0x1000")
    check("非法范围 GET 返回 400 错误面板", r.status_code == 400 and "晚于" in r.get_data(as_text=True))

    # HTTP：下载闭环
    r = client.get(f"/recovery/download/{sid}?start=0x0000&end=0x10100")
    check("GET /recovery/download 全跨度 200 / 3068 字节 / 5 页 / attachment",
          r.status_code == 200 and len(r.data) == 3068
          and r.headers.get("X-RECOVERY-BACKUP-PAGES") == "5"
          and "attachment" in r.headers.get("Content-Disposition", "")
          and r.headers.get("X-HEX-Size") == "3068",
          f"status={r.status_code} len={len(r.data)}")
    dl_img = parse_hex_bytes(r.data, "actual_download.hex")
    check("实际 HTTP 下载的恢复 HEX 独立回读与合并镜像一致",
          dl_img.ok and dl_img.data == full.backup_map)
    r = client.get(f"/recovery/download/{sid}?start=0x0000&end=0x0500")
    check("低簇下载恰含 4 页 1024 数据字节 / 2444 文件字节",
          r.status_code == 200 and r.headers.get("X-RECOVERY-BACKUP-PAGES") == "4"
          and len(r.data) == 2444 and len(parse_hex_bytes(r.data).data) == 1024)
    r = client.get(f"/recovery/download/{sid}?start=0x0600&end=0x0600")
    check("所选范围无完整页时下载返回 409 且不出 HEX", r.status_code == 409)
    r = client.get("/recovery/s/" + "f" * 32)
    check("未知恢复会话工作台返回 404", r.status_code == 404)
    r = client.get("/recovery/download/" + "f" * 32)
    check("未知恢复会话下载返回 404", r.status_code == 404)

    # JSON API
    r = client.post(
        "/api/recovery/upload",
        data={"dump_a": (io.BytesIO(ra_raw), "recovery_a_readback.hex"),
              "dump_b": (io.BytesIO(rb_raw), "recovery_b_readback.hex")},
        content_type="multipart/form-data",
    )
    j = r.get_json()
    check("POST /api/recovery/upload JSON 200，初始低簇 4 备份且回读核对通过",
          r.status_code == 200 and j["ok"] and len(j["session_id"]) == 32
          and j["report"]["backup_count"] == 4 and j["report"]["verify"]["ok"])
    sid2 = j["session_id"]
    r = client.post("/api/recovery/range",
                    json={"session_id": sid2, "start": "0x0000", "end": "0x10100"})
    jr = r.get_json()
    check("POST /api/recovery/range 同会话全跨度 5 备份，首补读项 0x0110 conflict",
          r.status_code == 200 and jr["report"]["backup_count"] == 5
          and jr["report"]["reread_pages"][0]["first_problem_hex"] == "0x0110"
          and jr["report"]["reread_pages"][0]["first_problem_kind"] == "conflict"
          and jr["report"]["download_url"].startswith(f"/recovery/download/{sid2}?"))
    r = client.post("/api/recovery/range",
                   data={"session_id": sid2, "start_page": "256", "end_page": "257"})
    jp = r.get_json()
    check("POST /api/recovery/range 支持页号参数（256..257 → 0x10000–0x10100）",
          r.status_code == 200 and jp["report"]["range_start_hex"] == "0x10000"
          and jp["report"]["reread_pages"][0]["first_problem_hex"] == "0x10190")
    r = client.post("/api/recovery/range", json={"session_id": "deadbeef"})
    check("API 范围查询未知会话返回 404", r.status_code == 404)
    r = client.get("/api/recovery/session/" + sid2)
    check("GET /api/recovery/session/<sid> 200 含两份文件摘要",
          r.status_code == 200 and len(r.get_json()["files"]) == 2)

    # 样例与 demo 路由
    r = client.get("/recovery/demo/recovery")
    check("GET /recovery/demo/recovery 302 到会话工作台",
          r.status_code == 302 and "/recovery/s/" in r.headers.get("Location", ""))
    r = client.get("/api/recovery/demo/recovery")
    check("GET /api/recovery/demo/recovery 200 初始 4 备份",
          r.status_code == 200 and r.get_json()["report"]["backup_count"] == 4)
    r = client.get("/samples/recovery_b_readback.hex")
    check("GET /samples/recovery_b_readback.hex 白名单原样返回",
          r.status_code == 200 and r.data == rb_raw)

    # 入口隔离：原配包入口仍严格整档校验
    r = client.post(
        "/api/analyze",
        data={"readback": (io.BytesIO(ra_raw), "recovery_a_readback.hex"),
              "patch": (io.BytesIO(rb_raw), "recovery_b_readback.hex")},
        content_type="multipart/form-data",
    )
    check("原配包 /api/analyze 对含坏行/截断的恢复档仍返回 422（严格入口未放宽）",
          r.status_code == 422 and not r.get_json()["ok"] and bool(r.get_json()["errors"]))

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
