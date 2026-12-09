"""Flask 路由与端到端 HTTP 行为测试。"""
import io
import re
from pathlib import Path

import pytest

from app.hexintel import parse_hex_bytes
from app.server import app

SAMPLES = Path(__file__).resolve().parent.parent / "samples"

TOKEN_RE = re.compile(rb"/download/([0-9a-f]{32})")


@pytest.fixture()
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def upload(client, key):
    rb = (SAMPLES / f"{key}_readback.hex").read_bytes()
    pt = (SAMPLES / f"{key}_patch.hex").read_bytes()
    data = {
        "readback": (io.BytesIO(rb), f"{key}_readback.hex"),
        "patch": (io.BytesIO(pt), f"{key}_patch.hex"),
    }
    return client.post("/analyze", data=data, content_type="multipart/form-data")


def test_health_and_index(client):
    assert client.get("/healthz").get_json() == {"status": "ok"}
    html = client.get("/").get_data(as_text=True)
    assert "温度记录仪参数配包工具" in html
    assert "cross64" in html and "docker compose" in html


def test_cross64_upload_success_and_download_roundtrip(client):
    resp = upload(client, "cross64")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "配包生成成功" in html
    assert "770" in html          # 写入数据字节数
    assert "1868" in html         # 下载 HEX 文件大小（与实际生成一致）
    assert "0x0000" in html and "0xFF00" in html and "0x10000" in html
    assert "模拟擦写回读：通过" in html

    m = TOKEN_RE.search(resp.get_data())
    assert m, "成功页必须包含下载链接"
    token = m.group(1).decode()

    dl = client.get(f"/download/{token}")
    assert dl.status_code == 200
    assert "attachment" in dl.headers["Content-Disposition"]
    assert int(dl.headers["X-HEX-Size"]) == len(dl.data) == 1868

    # 下载的 HEX 自身必须合法，且回读后正好是规划写入镜像
    pkg = parse_hex_bytes(dl.data, "package.hex")
    assert pkg.ok, [i.message for i in pkg.issues]
    assert len(pkg.data) == 770
    assert pkg.data[0x0010] == 0x34
    assert pkg.data[0x0100] == 0xC0 and pkg.data[0x0101] == 0x07
    assert pkg.data[0xFFF4] == 0x01
    assert pkg.data[0x10008] == 0x55 and pkg.data[0x10009] == 0x7F


def test_truncated_upload_blocks_download_with_file_and_line(client):
    resp = upload(client, "truncated")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "检查未通过" in html
    assert "truncated_patch.hex" in html
    assert "第 3 行" in html
    assert "截断" in html
    assert not TOKEN_RE.search(resp.get_data()), "出错时不得生成下载链接"


def test_gap_demo_reports_first_gap_and_no_download(client):
    resp = client.get("/demo/gap")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "检查未通过" in html
    assert "0x0040" in html
    assert "首个缺口" in html
    assert not TOKEN_RE.search(resp.get_data())


def test_demo_cross64_then_download(client):
    resp = client.get("/demo/cross64")
    assert resp.status_code == 200
    m = TOKEN_RE.search(resp.get_data())
    assert m
    dl = client.get(f"/download/{m.group(1).decode()}")
    assert dl.status_code == 200 and len(dl.data) == 1868


def test_checksum_and_overlap_demos_block(client):
    for key, needle in [("checksum", "校验和错误"), ("overlap", "地址重叠")]:
        html = client.get(f"/demo/{key}").get_data(as_text=True)
        assert "检查未通过" in html and needle in html
        assert "第 2 行" in html


def test_api_analyze_json_success_and_failure(client):
    rb = (SAMPLES / "cross64_readback.hex").read_bytes()
    pt = (SAMPLES / "cross64_patch.hex").read_bytes()
    ok = client.post(
        "/api/analyze",
        data={
            "readback": (io.BytesIO(rb), "rb.hex"),
            "patch": (io.BytesIO(pt), "p.hex"),
        },
        content_type="multipart/form-data",
    )
    assert ok.status_code == 200
    j = ok.get_json()
    assert j["ok"] is True
    assert j["write_byte_count"] == 770
    assert j["hex_size"] == 1868
    assert [p["hex"] for p in j["erase_pages"]] == ["0x0000", "0xFF00", "0x10000"]
    assert j["download_url"].startswith("/download/")

    bad = client.post(
        "/api/analyze",
        data={
            "readback": (io.BytesIO((SAMPLES / "truncated_readback.hex").read_bytes()), "r.hex"),
            "patch": (io.BytesIO((SAMPLES / "truncated_patch.hex").read_bytes()), "p.hex"),
        },
        content_type="multipart/form-data",
    )
    assert bad.status_code == 422
    jb = bad.get_json()
    assert jb["ok"] is False
    assert any(e["line"] == 3 for e in jb["errors"])


def test_missing_upload_fields(client):
    resp = client.post("/analyze", data={}, content_type="multipart/form-data")
    assert resp.status_code == 200
    assert "未收到闪存读回档" in resp.get_data(as_text=True)


def test_sample_file_route_and_unknown_token(client):
    r = client.get("/samples/cross64_patch.hex")
    assert r.status_code == 200
    assert r.data == (SAMPLES / "cross64_patch.hex").read_bytes()
    assert client.get("/samples/evil.hex").status_code == 404
    assert client.get("/download/deadbeef").status_code == 404


def test_demo_unknown_key(client):
    assert client.get("/demo/nope").status_code == 404
    assert client.get("/api/demo/nope").status_code == 404
