"""Flask 离线配包页服务。

启动：
    python -m app.server            # 本地直接运行，监听 0.0.0.0:8000
    docker compose up --build       # 容器方式（见仓库根 docker-compose.yml）
"""
from __future__ import annotations

import sys
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_from_directory

from .hexintel import parse_hex_bytes
from .planner import PlanResult, plan_update

BASE_DIR = Path(__file__).resolve().parent.parent
SAMPLES_DIR = BASE_DIR / "samples"

#: 内置样例场景：键 -> (读回档, 补丁, 标题, 说明, 是否成功)
DEMO_SCENARIOS: dict[str, dict] = {
    "cross64": {
        "readback": "cross64_readback.hex",
        "patch": "cross64_patch.hex",
        "title": "跨 64 KiB 边界（成功配包）",
        "desc": "04 记录把地址段切到 0x10000；含擦页与免擦页，验证绝对地址跨段比对。",
        "expect_ok": True,
    },
    "truncated": {
        "readback": "truncated_readback.hex",
        "patch": "truncated_patch.hex",
        "title": "尾部截断（应报错）",
        "desc": "补丁最后一行声明 8 字节数据但行尾被切断，且缺少 01 EOF，报文件名与行号。",
        "expect_ok": False,
    },
    "gap": {
        "readback": "gap_readback.hex",
        "patch": "gap_patch.hex",
        "title": "待擦页有缺口（应报首个缺口）",
        "desc": "0x0000 页需要擦除，但读回档缺 0x0040–0x007F，首个缺口为 0x0040。",
        "expect_ok": False,
    },
    "checksum": {
        "readback": "checksum_readback.hex",
        "patch": "checksum_patch.hex",
        "title": "校验和错误（额外错误样例）",
        "desc": "补丁第 2 行校验字节被改坏，标明文件与行号，禁止下载。",
        "expect_ok": False,
    },
    "overlap": {
        "readback": "overlap_readback.hex",
        "patch": "overlap_patch.hex",
        "title": "地址重叠（额外错误样例）",
        "desc": "读回档第 2 行数据区间与第 1 行重叠，标明文件与行号。",
        "expect_ok": False,
    },
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 离线小工具，16 MiB 上限

#: 成功配包的内存暂存：token -> 下载内容（单进程 + 线程锁）
_PACKAGES: dict[str, dict] = {}
_PACKAGES_LOCK = threading.Lock()
_PACKAGE_TTL_SECONDS = 3600
_PACKAGE_MAX_ENTRIES = 32


def _store_package(result: PlanResult) -> str:
    token = uuid.uuid4().hex
    now = time.time()
    with _PACKAGES_LOCK:
        # 简单清理过期/超额条目
        expired = [
            t
            for t, p in _PACKAGES.items()
            if now - p["created_at"] > _PACKAGE_TTL_SECONDS
        ]
        for t in expired:
            _PACKAGES.pop(t, None)
        while len(_PACKAGES) >= _PACKAGE_MAX_ENTRIES:
            oldest = min(_PACKAGES, key=lambda t: _PACKAGES[t]["created_at"])
            _PACKAGES.pop(oldest, None)
        _PACKAGES[token] = {
            "hex": result.hex_bytes,
            "filename": "temperature_recorder_config.hex",
            "created_at": now,
        }
    return token


def _all_uploaded_files() -> list[tuple[str, str, bytes]]:
    """收集 multipart 中全部文件：(字段名, 文件名, 字节)，保持表单顺序。"""
    collected: list[tuple[str, str, bytes]] = []
    for field_name in request.files.keys():
        for storage in request.files.getlist(field_name):
            if storage is not None and storage.filename:
                collected.append((field_name, storage.filename, storage.read()))
    return collected


def _pick_uploaded_files() -> tuple[
    tuple[str, bytes, str] | None,
    tuple[str, bytes, str] | None,
    list[str],
]:
    """从 multipart 表单中取读回档与补丁，兼容常见字段名与任意文件顺序。"""
    errors: list[str] = []
    all_files = _all_uploaded_files()

    rb_keys = ("readback", "readback_file", "flash_readback", "readback_hex", "flash")
    pt_keys = ("patch", "patch_file", "param_patch", "patch_hex", "params")

    def find(candidates: tuple[str, ...], keywords: tuple[str, ...]):
        for key in candidates:
            for field, filename, raw in all_files:
                if field == key:
                    return (filename, raw, field)
        # 按字段名/文件名中的关键词模糊匹配
        for field, filename, raw in all_files:
            hay = f"{field} {filename}".lower()
            if any(k in hay for k in keywords):
                return (filename, raw, field)
        return None

    readback = find(rb_keys, ("readback", "flash", "dump", "rb_", "rb."))
    patch = find(pt_keys, ("patch", "param", "patch", "pt_", "pt.", "new"))

    # 最后回退：按表单顺序取前两个文件（约定第一个为读回档、第二个为补丁）
    if readback is None and all_files:
        field, filename, raw = all_files[0]
        readback = (filename, raw, field)
    if patch is None and len(all_files) >= 2:
        for field, filename, raw in all_files[1:]:
            cand = (filename, raw, field)
            if readback is None or cand != readback:
                patch = cand
                break

    if readback is None:
        errors.append("未收到闪存读回档文件（表单字段名 readback）")
    elif not readback[1]:
        errors.append(f"读回档 {readback[0]} 内容为空")
    if patch is None:
        errors.append("未收到参数补丁文件（表单字段名 patch）")
    elif not patch[1]:
        errors.append(f"参数补丁 {patch[0]} 内容为空")

    return readback, patch, errors


def _run_pipeline(rb_name: str, rb_raw: bytes, pt_name: str, pt_raw: bytes) -> dict:
    """解析 + 规划，返回统一视图字典。"""
    rb_image = parse_hex_bytes(rb_raw, rb_name)
    pt_image = parse_hex_bytes(pt_raw, pt_name)

    parse_issues = list(rb_image.issues) + list(pt_image.issues)
    if parse_issues:
        return {
            "ok": False,
            "stage": "parse",
            "readback_name": rb_name,
            "patch_name": pt_name,
            "errors": [i.to_dict() for i in parse_issues],
            "changes": [],
            "page_plans": [],
            "erase_pages": [],
            "inplace_pages": [],
            "write_byte_count": 0,
            "hex_size": 0,
            "hex_size_kib": 0,
            "hex_line_count": 0,
            "download_url": None,
            "simulation": None,
        }

    result = plan_update(rb_image, pt_image)
    token = _store_package(result) if result.ok else None
    view = result.to_view(
        token=token,
        download_url=f"/download/{token}" if token else None,
    )
    view["stage"] = "plan"
    return view


def _render_index(ctx: dict | None = None, demo_key: str | None = None):
    return render_template(
        "index.html",
        ctx=ctx,
        scenarios=DEMO_SCENARIOS,
        demo_key=demo_key,
    )


@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


@app.get("/")
def index_get():
    return _render_index()


@app.post("/")
@app.post("/analyze")
def analyze_upload():
    readback, patch, file_errors = _pick_uploaded_files()
    if file_errors:
        ctx = {
            "ok": False,
            "stage": "upload",
            "readback_name": readback[0] if readback else None,
            "patch_name": patch[0] if patch else None,
            "errors": [
                {
                    "kind": "upload",
                    "kind_label": "上传问题",
                    "message": msg,
                    "filename": None,
                    "line": None,
                    "address": None,
                    "address_hex": None,
                }
                for msg in file_errors
            ],
            "changes": [],
            "page_plans": [],
            "erase_pages": [],
            "inplace_pages": [],
            "write_byte_count": 0,
            "hex_size": 0,
            "hex_size_kib": 0,
            "hex_line_count": 0,
            "download_url": None,
            "simulation": None,
        }
        return _render_index(ctx), 200
    assert readback is not None and patch is not None
    ctx = _run_pipeline(readback[0], readback[1], patch[0], patch[1])
    return _render_index(ctx)


@app.get("/demo/<key>")
def demo(key: str):
    scenario = DEMO_SCENARIOS.get(key)
    if scenario is None:
        return _render_index(
            {
                "ok": False,
                "stage": "demo",
                "readback_name": None,
                "patch_name": None,
                "errors": [
                    {
                        "kind": "upload",
                        "kind_label": "样例不存在",
                        "message": f"未知样例场景：{key}",
                        "filename": None,
                        "line": None,
                        "address": None,
                        "address_hex": None,
                    }
                ],
                "changes": [],
                "page_plans": [],
                "erase_pages": [],
                "inplace_pages": [],
                "write_byte_count": 0,
                "hex_size": 0,
                "hex_size_kib": 0,
                "hex_line_count": 0,
                "download_url": None,
                "simulation": None,
            },
            demo_key=key,
        ), 404
    rb_path = SAMPLES_DIR / scenario["readback"]
    pt_path = SAMPLES_DIR / scenario["patch"]
    rb_raw = rb_path.read_bytes()
    pt_raw = pt_path.read_bytes()
    ctx = _run_pipeline(scenario["readback"], rb_raw, scenario["patch"], pt_raw)
    ctx["source"] = "demo"
    ctx["demo_title"] = scenario["title"]
    return _render_index(ctx, demo_key=key)


@app.get("/samples/<path:filename>")
def sample_file(filename: str):
    # 只允许 samples 目录内的 .hex 且必须在样例清单中
    allowed = {
        s["readback"] for s in DEMO_SCENARIOS.values()
    } | {s["patch"] for s in DEMO_SCENARIOS.values()}
    if filename not in allowed:
        from flask import abort

        abort(404)
    return send_from_directory(
        SAMPLES_DIR,
        filename,
        as_attachment=True,
        download_name=filename,
        mimetype="text/plain",
    )


@app.get("/download/<token>")
def download(token: str):
    with _PACKAGES_LOCK:
        package = _PACKAGES.get(token)
    if package is None:
        from flask import abort

        abort(404, description="配包已过期或不存在，请重新分析生成")
    response = app.response_class(package["hex"], mimetype="application/octet-stream")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{package["filename"]}"'
    )
    response.headers["X-HEX-Size"] = str(len(package["hex"]))
    return response


@app.post("/api/analyze")
def api_analyze():
    """JSON 接口，便于自动化核验。成功 200，任何检查失败 422。"""
    readback, patch, file_errors = _pick_uploaded_files()
    if file_errors:
        return jsonify(ok=False, errors=file_errors), 400
    assert readback is not None and patch is not None
    ctx = _run_pipeline(readback[0], readback[1], patch[0], patch[1])
    if not ctx["ok"]:
        return jsonify(ctx), 422
    return jsonify(ctx), 200


@app.get("/api/demo/<key>")
def api_demo(key: str):
    scenario = DEMO_SCENARIOS.get(key)
    if scenario is None:
        return jsonify(ok=False, error=f"unknown scenario {key}"), 404
    ctx = _run_pipeline(
        scenario["readback"],
        (SAMPLES_DIR / scenario["readback"]).read_bytes(),
        scenario["patch"],
        (SAMPLES_DIR / scenario["patch"]).read_bytes(),
    )
    return jsonify(ctx), (200 if ctx["ok"] else 422)


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    app.run(host="0.0.0.0", port=port, threaded=True)


if __name__ == "__main__":
    main()
