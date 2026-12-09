"""读回档恢复：容错解析规则、双档合并页判定、HTTP 会话与下载闭环测试。"""
import io
import re
from pathlib import Path

import pytest

from app.hexintel import build_hex_text, build_record_line, parse_hex_bytes, parse_hex_text
from app.recovery import (
    PAGE_SIZE,
    RangeError,
    analyze_range,
    parse_recovery_bytes,
    parse_recovery_text,
    resolve_range,
    suggested_clusters,
)
from app.server import app

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
SID_RE = re.compile(rb"/recovery/s/([0-9a-f]{32})")


def tamper(line: str) -> str:
    """把合法记录行的校验字节改成另一个值。"""
    return line[:-2] + ("00" if line[-2:] != "00" else "01")


def eof() -> str:
    return build_record_line(0, 0x01, b"")


@pytest.fixture()
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


@pytest.fixture()
def recovery_pair():
    a = (SAMPLES / "recovery_a_readback.hex").read_bytes()
    b = (SAMPLES / "recovery_b_readback.hex").read_bytes()
    return a, b


def parse_pair():
    fa = parse_recovery_bytes((SAMPLES / "recovery_a_readback.hex").read_bytes(),
                               "recovery_a_readback.hex")
    fb = parse_recovery_bytes((SAMPLES / "recovery_b_readback.hex").read_bytes(),
                             "recovery_b_readback.hex")
    return fa, fb


# ---------------------------------------------------------------------------
# 容错解析：取证规则
# ---------------------------------------------------------------------------

def test_good_data_records_adopted_with_default_zero_base():
    text = "\n".join([
        build_record_line(0x0000, 0x00, bytes([0x10, 0x20])),
        eof(),
    ]) + "\n"
    rf = parse_recovery_text(text, "good.hex")
    assert rf.observations[0x0000][0].value == 0x10
    assert rf.observations[0x0001][0].value == 0x20
    assert rf.basis_gaps == []
    assert rf.eof_line == 2


def test_bad_checksum_data_line_skipped_without_losing_basis():
    text = "\n".join([
        build_record_line(0x0000, 0x00, bytes([0x11])),
        tamper(build_record_line(0x0010, 0x00, bytes([0x34]))),  # 校验坏的 00
        build_record_line(0x0020, 0x00, bytes([0x56])),
        eof(),
    ]) + "\n"
    rf = parse_recovery_text(text, "badcksum.hex")
    assert 0x0010 not in rf.observations
    assert rf.observations[0x0000][0].value == 0x11
    assert rf.observations[0x0020][0].value == 0x56
    assert rf.basis_gaps == []  # 坏数据行不动摇高地址依据
    assert any(d.kind == "checksum" and d.line == 2 and not d.basis_invalidated
               for d in rf.diagnostics)


def test_tail_truncation_keeps_all_previous_confirmed_data():
    text = "\n".join([
        build_record_line(0x0000, 0x00, bytes(range(16))),
        build_record_line(0x0010, 0x00, bytes(range(16, 32))),
        ":20020000AABBCCDD",  # 声明 32B 却被齐根切断，无校验无 EOF
    ])
    rf = parse_recovery_text(text, "tail.hex")
    assert len(rf.observations) == 32  # 前面两行 32 字节全部保留
    assert rf.observations[0x001F][0].value == 31
    assert rf.eof_line is None
    assert any(d.kind == "truncation" and d.line == 3 for d in rf.diagnostics)
    assert any(d.kind == "eof-missing" for d in rf.diagnostics)
    assert rf.basis_gaps == []


def test_corrupt_04_checksum_invalidates_basis_until_next_valid_04():
    text = "\n".join([
        build_record_line(0x0000, 0x00, bytes([0x11])),                    # 1: 0x0000=11
        tamper(build_record_line(0, 0x04, (1).to_bytes(2, "big"))),       # 2: 损坏 04
        build_record_line(0x0000, 0x00, bytes([0xAA])),                   # 3: 盲区，剔除
        build_record_line(0, 0x04, (1).to_bytes(2, "big")),               # 4: 有效 04 upper=1
        build_record_line(0x0000, 0x00, bytes([0xBB])),                   # 5: 0x10000=BB
        eof(),                                                            # 6
    ]) + "\n"
    rf = parse_recovery_text(text, "bad04.hex")
    assert rf.observations[0x0000][0].value == 0x11
    assert rf.observations[0x10000][0].value == 0xBB
    assert not any(o.value == 0xAA for obs in rf.observations.values() for o in obs)
    assert len(rf.basis_gaps) == 1
    gap = rf.basis_gaps[0]
    assert (gap.start_line, gap.end_line) == (2, 4)
    assert any(d.line == 2 and d.kind == "checksum" and d.basis_invalidated
               for d in rf.diagnostics)
    assert any(d.line == 3 and d.kind == "basis-lost" for d in rf.diagnostics)
    assert any(d.line == 4 and d.kind == "info" and "0x0001" in d.message
               for d in rf.diagnostics)


def test_corrupt_04_bad_length_invalidates_basis():
    # 校验和正确但 04 数据长度为 1（非法）
    bad_len04 = build_record_line(0, 0x04, b"\x00")
    text = "\n".join([
        bad_len04,
        build_record_line(0x0100, 0x00, bytes([0x01])),
        build_record_line(0, 0x04, (0).to_bytes(2, "big")),
        build_record_line(0x0200, 0x00, bytes([0x02])),
        eof(),
    ]) + "\n"
    rf = parse_recovery_text(text, "badlen04.hex")
    assert 0x0100 not in rf.observations  # 盲区数据
    assert rf.observations[0x0200][0].value == 0x02
    assert rf.basis_gaps[0].start_line == 1 and rf.basis_gaps[0].end_line == 3


def test_unknown_type_02_line_invalidates_basis():
    text = "\n".join([
        build_record_line(0, 0x04, (0).to_bytes(2, "big")),               # 1
        build_record_line(0x0000, 0x00, bytes([0x01])),                   # 2
        build_record_line(0x0000, 0x02, b"\x00\x00"),                     # 3 类型 02（校验正确）
        build_record_line(0x0010, 0x00, bytes([0x02])),                   # 4 盲区
        build_record_line(0, 0x04, (0).to_bytes(2, "big")),               # 5 恢复
        build_record_line(0x0020, 0x00, bytes([0x03])),                   # 6
        eof(),
    ]) + "\n"
    rf = parse_recovery_text(text, "type02.hex")
    assert rf.observations[0x0000][0].value == 0x01
    assert 0x0010 not in rf.observations
    assert rf.observations[0x0020][0].value == 0x03
    assert rf.basis_gaps == [] or rf.basis_gaps[0].end_line == 5
    assert any(d.line == 3 and d.kind == "record-type" and d.basis_invalidated
               for d in rf.diagnostics)


def test_unparseable_bad_line_invalidates_basis_to_eof():
    text = "\n".join([
        build_record_line(0x0000, 0x00, bytes([0x01])),   # 1 已确认
        "XXXX-not-a-record",                               # 2 类型不可读 -> 依据失效
        build_record_line(0x0010, 0x00, bytes([0x02])),    # 3 到文件尾无有效 04 -> 剔除
    ])
    rf = parse_recovery_text(text, "garbage.hex")
    assert rf.observations[0x0000][0].value == 0x01
    assert 0x0010 not in rf.observations
    assert rf.basis_gaps[0].start_line == 2 and rf.basis_gaps[0].end_line is None


def test_empty_file_reported():
    rf = parse_recovery_text("", "empty.hex")
    assert rf.diagnostics and rf.diagnostics[0].kind == "empty"
    assert rf.observations == {}


# ---------------------------------------------------------------------------
# 双档合并与页判定（内置综合样例的预期数字）
# ---------------------------------------------------------------------------

def test_recovery_sample_designated_pages_and_first_problems():
    fa, fb = parse_pair()
    # A 档取证数字
    assert fa.usable_data_bytes == 1504 and len(fa.adopted_records) == 47
    assert [(g.start_line, g.end_line) for g in fa.basis_gaps] == [(28, 33)]
    # B 档取证数字
    assert fb.usable_data_bytes == 1536 and len(fb.adopted_records) == 48
    assert [(g.start_line, g.end_line) for g in fb.basis_gaps] == [(47, 52)]

    low = analyze_range([fa, fb], 0x0000, 0x0500)
    assert low.backup_pages == [0x0000, 0x0200, 0x0300, 0x0400]
    by_page = {p.page_start: p for p in low.pages}
    p1 = by_page[0x0100]
    assert p1.status == "reread" and p1.first_problem_kind == "conflict"
    assert p1.first_problem_address == 0x0110
    p5 = by_page[0x0500]
    assert p5.status == "reread" and p5.first_problem_kind == "missing"
    assert p5.first_problem_address == 0x0540
    # 互补页：P3 两档覆盖不重叠但并集完整
    assert by_page[0x0300].status == "backup"
    assert [c["known_count"] for c in by_page[0x0300].coverage] == [64, 192]

    high = analyze_range([fa, fb], 0x10000, 0x10100)
    assert high.backup_pages == [0x10000]
    ph = {p.page_start: p for p in high.pages}[0x10100]
    assert ph.first_problem_kind == "conflict" and ph.first_problem_address == 0x10190

    full = analyze_range([fa, fb], 0x0000, 0x10100)
    assert full.backup_pages == [0x0000, 0x0200, 0x0300, 0x0400, 0x10000]
    assert full.backup_map and len(full.backup_map) == 5 * PAGE_SIZE == 1280
    assert full.verify["ok"] and full.verify["checked_bytes"] == 1280
    # 下载 HEX 重新解析后与合并镜像逐字节一致
    re_img = parse_hex_text(full.hex_text, "recheck.hex")
    assert re_img.ok and re_img.data == full.backup_map
    assert full.hex_size == len(full.hex_bytes) == 3068


def test_union_completes_page_from_disjoint_halves():
    a_map = {a: (a & 0xFF) for a in range(0x0000, 0x0080)}   # 前半页
    b_map = {a: (a & 0xFF) for a in range(0x0080, 0x0100)}   # 后半页
    fa = parse_recovery_text(build_hex_text(a_map), "a.hex")
    fb = parse_recovery_text(build_hex_text(b_map), "b.hex")
    rep = analyze_range([fa, fb], 0x0000, 0x0000)
    assert rep.backup_pages == [0x0000]
    page = rep.pages[0]
    assert page.known_count == 256 and page.dual_source_count == 0
    assert page.to_dict()["fully_cross_checked"] is False  # 单档补齐，非双读一致


def test_conflict_and_missing_first_address_ordering():
    # A 整页（两档都缺 0x0020）；B 在 0x0005 冲突 -> 首问题是更早的冲突 0x0005
    a_map = {a: (a * 7 + 1) & 0xFF for a in range(0x0000, 0x0100) if a != 0x0020}
    b_map = dict(a_map)
    b_map[0x0005] = 0x00
    fa = parse_recovery_text(build_hex_text(a_map), "a.hex")
    fb = parse_recovery_text(build_hex_text(b_map), "b.hex")
    rep = analyze_range([fa, fb], 0x0000, 0x0000)
    p = rep.pages[0]
    assert p.status == "reread"
    assert p.first_problem_address == 0x0005
    assert p.first_problem_kind == "conflict"

    # 冲突在 0x0030、两档都缺 0x0010 -> 首问题为缺失 0x0010
    a_map2 = {a: (a * 13 + 3) & 0xFF for a in range(0x0000, 0x0100) if a != 0x0010}
    b_map2 = dict(a_map2)
    b_map2[0x0030] = (b_map2[0x0030] + 1) & 0xFF
    fa2 = parse_recovery_text(build_hex_text(a_map2), "a2.hex")
    fb2 = parse_recovery_text(build_hex_text(b_map2), "b2.hex")
    rep2 = analyze_range([fa2, fb2], 0x0000, 0x0000)
    p2 = rep2.pages[0]
    assert p2.first_problem_address == 0x0010
    assert p2.first_problem_kind == "missing"


def test_range_resolution_and_validation():
    assert resolve_range("0x0000", "0x0100") == (0x0000, 0x0100)
    assert resolve_range("0x0010", "0x01F0") == (0x0000, 0x0100)  # 向下对齐
    assert resolve_range(start_page=256, end_page=257) == (0x10000, 0x10100)
    with pytest.raises(RangeError):
        resolve_range("0x0200", "0x0100")
    with pytest.raises(RangeError):
        resolve_range(0, 0x1000000)  # 65537 页，超上限
    with pytest.raises(RangeError):
        resolve_range("not-hex", "0x0100")
    with pytest.raises(RangeError):
        resolve_range(0x100000000, 0x100000100)  # 超 32 位页首


def test_suggested_clusters_group_by_04_segment():
    fa, fb = parse_pair()
    clusters = suggested_clusters([fa, fb])
    assert [c["start_hex"] for c in clusters] == ["0x0000", "0x10000"]
    assert clusters[0]["end_hex"] == "0x0500"
    assert clusters[1]["end_hex"] == "0x10100"


# ---------------------------------------------------------------------------
# HTTP 全链路
# ---------------------------------------------------------------------------

def test_recovery_page_and_home_entry(client):
    r = client.get("/recovery")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "读回档恢复" in html
    assert 'name="readback_a"' in html and 'name="readback_b"' in html
    assert "/recovery/demo/recovery" in html
    home = client.get("/").get_data(as_text=True)
    assert "/recovery" in home and "读回档恢复入口" in home


def test_recovery_upload_then_repeated_range_switches_without_reupload(client, recovery_pair):
    a, b = recovery_pair
    r = client.post("/recovery/upload", data={
        "readback_a": (io.BytesIO(a), "recovery_a_readback.hex"),
        "readback_b": (io.BytesIO(b), "recovery_b_readback.hex"),
    }, content_type="multipart/form-data")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    m = SID_RE.search(r.data)
    assert m, "上传结果页必须包含会话链接 /recovery/s/<sid>"
    sid = m.group(1).decode()
    assert "恢复会话已建立" in html
    assert "recovery_a_readback.hex" in html and "recovery_b_readback.hex" in html
    # 初始为低地址簇
    assert "0x0110" in html and "0x0540" in html

    # 反复切换范围：同一 sid，无需重传
    h_high = client.get(f"/recovery/s/{sid}?start=0x10000&end=0x10100").get_data(as_text=True)
    assert "0x10190" in h_high and "同址冲突" in h_high
    h_full = client.get(f"/recovery/s/{sid}?start=0x0000&end=0x10100").get_data(as_text=True)
    for needle in ["0x0000", "0x0200", "0x0300", "0x0400", "0x10000",
                   "0x0110", "0x0540", "0x10190", "首个缺失"]:
        assert needle in h_full, needle
    # 非法范围返回 400 错误面板
    bad = client.get(f"/recovery/s/{sid}?start=0x2000&end=0x1000")
    assert bad.status_code == 400 and "晚于" in bad.get_data(as_text=True)


def test_recovery_download_contains_only_complete_pages_and_roundtrips(client, recovery_pair):
    a, b = recovery_pair
    sid = SID_RE.search(client.post("/recovery/upload", data={
        "readback_a": (io.BytesIO(a), "a.hex"),
        "readback_b": (io.BytesIO(b), "b.hex"),
    }, content_type="multipart/form-data").data).group(1).decode()

    dl = client.get(f"/recovery/download/{sid}?start=0x0000&end=0x10100")
    assert dl.status_code == 200
    assert "attachment" in dl.headers["Content-Disposition"]
    assert dl.headers["X-RECOVERY-BACKUP-PAGES"] == "5"
    assert int(dl.headers["X-HEX-Size"]) == len(dl.data) == 3068
    img = parse_hex_bytes(dl.data, "backup.hex")
    assert img.ok and len(img.data) == 1280
    fa, fb = parse_pair()
    expected = analyze_range([fa, fb], 0x0000, 0x10100).backup_map
    assert img.data == expected

    # 低簇下载恰为 4 页 1024 字节
    dl_low = client.get(f"/recovery/download/{sid}?start=0x0000&end=0x0500")
    assert dl_low.status_code == 200
    assert dl_low.headers["X-RECOVERY-BACKUP-PAGES"] == "4"
    assert len(parse_hex_bytes(dl_low.data).data) == 1024

    # 单页下载（P1 冲突页）-> 409，不出 HEX
    dl_bad = client.get(f"/recovery/download/{sid}?start=0x0100&end=0x0100")
    assert dl_bad.status_code == 409


def test_recovery_unknown_session_and_missing_files(client):
    assert client.get("/recovery/s/" + "a" * 32).status_code == 404
    assert client.get("/recovery/download/" + "a" * 32).status_code == 404
    r = client.post("/recovery/upload", data={}, content_type="multipart/form-data")
    assert r.status_code == 200
    empty_html = r.get_data(as_text=True)
    assert "需要同时上传" in empty_html and "当前仅收到 0 个文件" in empty_html
    r2 = client.post("/recovery/upload", data={
        "readback_a": (io.BytesIO(b":00000001FF\n"), "one.hex"),
    }, content_type="multipart/form-data")
    assert "仅收到 1 个文件" in r2.get_data(as_text=True)


def test_recovery_json_api_session_and_range(client, recovery_pair):
    a, b = recovery_pair
    r = client.post("/api/recovery/upload", data={
        "dump_a": (io.BytesIO(a), "recovery_a_readback.hex"),
        "dump_b": (io.BytesIO(b), "recovery_b_readback.hex"),
    }, content_type="multipart/form-data")
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] is True and len(j["session_id"]) == 32
    assert j["report"]["backup_count"] == 4  # 初始低簇
    assert j["report"]["verify"]["ok"] is True
    sid = j["session_id"]

    r2 = client.post("/api/recovery/range", json={
        "session_id": sid, "start": "0x0000", "end": "0x10100"})
    assert r2.status_code == 200
    jr = r2.get_json()
    assert jr["report"]["backup_count"] == 5
    assert jr["report"]["reread_count"] == 253
    assert jr["report"]["reread_pages"][0] == {
        "page_hex": "0x0100", "first_problem_hex": "0x0110", "first_problem_kind": "conflict"}
    assert jr["report"]["download_url"].startswith(f"/recovery/download/{sid}?")

    # 页号方式 + 表单编码
    r3 = client.post("/api/recovery/range", data={
        "session_id": sid, "start_page": "256", "end_page": "257"})
    assert r3.status_code == 200
    j3 = r3.get_json()
    assert j3["report"]["range_start_hex"] == "0x10000"
    assert j3["report"]["reread_pages"] == [
        {"page_hex": "0x10100", "first_problem_hex": "0x10190", "first_problem_kind": "conflict"}]

    assert client.get(f"/api/recovery/session/{sid}").status_code == 200
    assert client.post("/api/recovery/range", json={"session_id": "dead"}).status_code == 404
    assert client.post("/api/recovery/range", json={
        "session_id": sid, "start": "0x1000", "end": "0x0000"}).status_code == 400

    # JSON 上传缺文件 -> 400
    assert client.post("/api/recovery/upload", data={},
                       content_type="multipart/form-data").status_code == 400


def test_recovery_alternative_range_and_analyze_aliases(client, recovery_pair):
    a, b = recovery_pair
    # /api/recovery/analyze 是上传接口的 JSON 别名
    r = client.post("/api/recovery/analyze", data={
        "readback_a": (io.BytesIO(a), "a.hex"),
        "readback_b": (io.BytesIO(b), "b.hex"),
    }, content_type="multipart/form-data")
    assert r.status_code == 200 and r.get_json()["ok"]
    sid = r.get_json()["session_id"]

    # HTML 表单 POST 范围别名
    rp = client.post(f"/recovery/range/{sid}", data={"start": "0x10000", "end": "0x10100"})
    assert rp.status_code == 200
    assert "0x10190" in rp.get_data(as_text=True)

    # JSON 范围接口也支持 GET query
    rg = client.get(f"/api/recovery/range?session_id={sid}&start=0x0000&end=0x0500")
    assert rg.status_code == 200
    assert rg.get_json()["report"]["backup_count"] == 4

    # HTML 上传别名 /recovery/analyze
    ra = client.post("/recovery/analyze", data={
        "readback_a": (io.BytesIO(a), "a.hex"),
        "readback_b": (io.BytesIO(b), "b.hex"),
    }, content_type="multipart/form-data")
    assert ra.status_code == 200 and "恢复会话已建立" in ra.get_data(as_text=True)


def test_recovery_path_aliases_and_upload_time_range(client, recovery_pair):
    a, b = recovery_pair
    for alias in ("/readback", "/recover"):
        r = client.get(alias)
        assert r.status_code == 302 and r.headers["Location"] == "/recovery"
    # 上传时直接带范围：返回的工作台即该范围（高簇含 0x10190）
    r = client.post("/recovery/upload", data={
        "readback_a": (io.BytesIO(a), "a.hex"),
        "readback_b": (io.BytesIO(b), "b.hex"),
        "start": "0x10000", "end": "0x10100",
    }, content_type="multipart/form-data")
    assert r.status_code == 200
    h = r.get_data(as_text=True)
    # 高簇视图的补读说明（样例描述里虽也有 0x10190，但完整判定消息只在结果表中出现）
    assert "首个冲突绝对地址 0x10190" in h
    assert "首个缺失绝对地址 0x0540" not in h  # 0x0540 属于低簇，不在本次高簇结果中
    # 非法上传范围 -> 400 错误面板
    bad = client.post("/recovery/upload", data={
        "readback_a": (io.BytesIO(a), "a.hex"),
        "readback_b": (io.BytesIO(b), "b.hex"),
        "start": "0x9999", "end": "0x0000",
    }, content_type="multipart/form-data")
    assert bad.status_code == 400 and "晚于" in bad.get_data(as_text=True)
    # JSON 上传带页号范围
    j = client.post("/api/recovery/upload", data={
        "readback_a": (io.BytesIO(a), "a.hex"),
        "readback_b": (io.BytesIO(b), "b.hex"),
        "start_page": "256", "end_page": "257",
    }, content_type="multipart/form-data").get_json()
    assert j["range"]["start_hex"] == "0x10000"
    assert j["report"]["reread_pages"][0]["first_problem_hex"] == "0x10190"


def test_recovery_demo_routes(client):
    r = client.get("/recovery/demo/recovery")
    assert r.status_code == 302
    assert "/recovery/s/" in r.headers["Location"]
    final = client.get("/recovery/demo/recovery", follow_redirects=True)
    assert final.status_code == 200
    assert "恢复会话已建立" in final.get_data(as_text=True)

    j = client.get("/api/recovery/demo/recovery").get_json()
    assert j["ok"] and j["report"]["backup_count"] == 4
    assert client.get("/recovery/demo/nope").status_code == 404
    assert client.get("/api/recovery/demo/nope").status_code == 404


def test_recovery_sample_files_served_and_whitelisted(client):
    for name in ("recovery_a_readback.hex", "recovery_b_readback.hex"):
        r = client.get(f"/samples/{name}")
        assert r.status_code == 200
        assert r.data == (SAMPLES / name).read_bytes()
    assert client.get("/samples/recovery_evil.hex").status_code == 404


def test_strict_package_entry_still_requires_whole_file_validation(client, recovery_pair):
    """原配包入口不得被恢复容错逻辑放宽：带坏行的恢复样例对它仍是 422。"""
    a, b = recovery_pair
    r = client.post("/api/analyze", data={
        "readback": (io.BytesIO(a), "recovery_a_readback.hex"),
        "patch": (io.BytesIO(b), "recovery_b_readback.hex"),
    }, content_type="multipart/form-data")
    assert r.status_code == 422
    j = r.get_json()
    assert not j["ok"] and j["errors"]
    html = client.post("/analyze", data={
        "readback": (io.BytesIO(a), "recovery_a_readback.hex"),
        "patch": (io.BytesIO(b), "recovery_b_readback.hex"),
    }, content_type="multipart/form-data").get_data(as_text=True)
    assert "检查未通过" in html
    assert not SID_RE.search(client.post("/analyze", data={
        "readback": (io.BytesIO(a), "recovery_a_readback.hex"),
        "patch": (io.BytesIO(b), "recovery_b_readback.hex"),
    }, content_type="multipart/form-data").data)
