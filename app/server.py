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

from flask import Flask, Response, jsonify, redirect, render_template, request, send_from_directory

from .hexintel import parse_hex_bytes
from .planner import PlanResult, plan_update
from .recovery import (
    RangeError,
    analyze_range,
    default_range,
    parse_recovery_bytes,
    resolve_range,
    suggested_clusters,
)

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

#: 读回恢复内置场景：键 -> 两份同机同状态读回档
RECOVERY_SCENARIOS: dict[str, dict] = {
    "recovery": {
        "a": "recovery_a_readback.hex",
        "b": "recovery_b_readback.hex",
        "title": "双档不完整互补恢复（综合样例）",
        "desc": (
            "两份读回都不完整：A 含校验和坏数据行、损坏 04、高地址盲区与尾部截断；"
            "B 含类型不明的 02 坏行与盲区。互补后 0x0000/0x0200/0x0300/0x0400/0x10000 "
            "五页可备份；0x0100 冲突首址 0x0110、0x0500 缺失首址 0x0540、"
            "0x10100 冲突首址 0x10190 需补读。"
        ),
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


#: 读回恢复会话：sid -> 两份容错解析结果（上传一次，反复切换页范围）
_RECOVERY_SESSIONS: dict[str, dict] = {}
_RECOVERY_LOCK = threading.Lock()
_RECOVERY_TTL_SECONDS = 3600
_RECOVERY_MAX_ENTRIES = 32


def _store_recovery_session(files: list) -> str:
    sid = uuid.uuid4().hex
    now = time.time()
    with _RECOVERY_LOCK:
        expired = [
            t
            for t, sess in _RECOVERY_SESSIONS.items()
            if now - sess["created_at"] > _RECOVERY_TTL_SECONDS
        ]
        for t in expired:
            _RECOVERY_SESSIONS.pop(t, None)
        while len(_RECOVERY_SESSIONS) >= _RECOVERY_MAX_ENTRIES:
            oldest = min(
                _RECOVERY_SESSIONS, key=lambda t: _RECOVERY_SESSIONS[t]["created_at"]
            )
            _RECOVERY_SESSIONS.pop(oldest, None)
        _RECOVERY_SESSIONS[sid] = {
            "files": files,
            "created_at": now,
            "last_start": 0,
            "last_end": 0,
        }
    return sid


def _get_recovery_session(sid: str | None) -> dict | None:
    if not sid:
        return None
    with _RECOVERY_LOCK:
        sess = _RECOVERY_SESSIONS.get(sid)
        if sess is None:
            return None
        if time.time() - sess["created_at"] > _RECOVERY_TTL_SECONDS:
            _RECOVERY_SESSIONS.pop(sid, None)
            return None
        return sess


def _pick_recovery_files() -> tuple[list[tuple[str, bytes]], list[str]]:
    """收集恢复入口的两份读回档，兼容常见字段名与按表单顺序取前两个文件。"""
    all_files = _all_uploaded_files()
    if len(all_files) < 2:
        return [], [
            f"读回恢复需要同时上传同一记录仪、同一刷写状态导出的两份 Intel HEX "
            f"读回档（当前仅收到 {len(all_files)} 个文件）"
        ]

    def pick(candidates: tuple[str, ...], keywords: tuple[str, ...], used: set[int]):
        for key in candidates:
            for i, (field_name, _filename, _raw) in enumerate(all_files):
                if i not in used and field_name == key:
                    return i
        for i, (field_name, filename, _raw) in enumerate(all_files):
            if i in used:
                continue
            hay = f"{field_name} {filename}".lower()
            if any(k in hay for k in keywords):
                return i
        return None

    ia = pick(
        ("readback_a", "readback1", "dump_a", "rb_a", "readback_first", "readback"),
        ("readback-a", "readback1", "dump-a", "rb-a", "first", "a_readback", "_a."),
        set(),
    )
    if ia is None:
        ia = 0
    ib = pick(
        ("readback_b", "readback2", "dump_b", "rb_b", "readback_second", "readback"),
        ("readback-b", "readback2", "dump-b", "rb-b", "second", "b_readback", "_b."),
        {ia},
    )
    if ib is None:
        ib = next((i for i in range(len(all_files)) if i != ia), None)
    if ib is None:
        return [], ["未能确定第二份读回档，请使用 readback_a / readback_b 两个文件字段上传"]

    chosen = [all_files[ia], all_files[ib]]
    pairs = [(filename, raw) for _field, filename, raw in chosen]
    errors = [f"读回档 {name} 内容为空" for name, raw in pairs if not raw]
    return pairs, errors


def _recovery_ctx(
    sid: str, files: list, report, *, source: str | None = None, demo_title: str | None = None
) -> dict:
    start_hex = f"0x{report.range_start:04X}"
    end_hex = f"0x{report.range_end:04X}"
    full_start, full_end = default_range(files)
    return {
        "sid": sid,
        "source": source,
        "demo_title": demo_title,
        "files": [f.summary_dict() for f in files],
        "start_hex": start_hex,
        "end_hex": end_hex,
        "full_start_hex": f"0x{full_start:04X}",
        "full_end_hex": f"0x{full_end:04X}",
        "clusters": report.clusters,
        "report": report.to_dict(),
        "download_url": f"/recovery/download/{sid}?start={start_hex}&end={end_hex}",
        "fatal": None,
    }


def _render_recovery(ctx: dict, status: int = 200):
    return render_template(
        "recovery.html", rctx=ctx, recovery_scenarios=RECOVERY_SCENARIOS
    ), status


def _recovery_fatal(messages: list[str], status: int = 200):
    return _render_recovery({"fatal": messages}, status=status)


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
    allowed |= {sc["a"] for sc in RECOVERY_SCENARIOS.values()}
    allowed |= {sc["b"] for sc in RECOVERY_SCENARIOS.values()}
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


# ===========================================================================
# 读回档恢复入口：上传两份不完整读回 -> 会话 -> 反复切换页范围 -> 备份 HEX
# ===========================================================================

def _load_recovery_scenario(key: str) -> tuple[list, dict] | None:
    scenario = RECOVERY_SCENARIOS.get(key)
    if scenario is None:
        return None
    files = [
        parse_recovery_bytes((SAMPLES_DIR / scenario["a"]).read_bytes(), scenario["a"]),
        parse_recovery_bytes((SAMPLES_DIR / scenario["b"]).read_bytes(), scenario["b"]),
    ]
    return files, scenario


def _initial_range(files: list) -> tuple[int, int]:
    """初始范围取第一个证据页簇（低地址段），其余簇由页面快捷链接切换。"""
    clusters = suggested_clusters(files)
    if clusters:
        return clusters[0]["start"], clusters[0]["end"]
    return default_range(files)


@app.get("/recovery")
@app.get("/readback")
@app.get("/recover")
def recovery_index():
    if request.path != "/recovery":
        return redirect("/recovery", code=302)
    return render_template(
        "recovery.html", rctx=None, recovery_scenarios=RECOVERY_SCENARIOS
    )


def _initial_range_from_request(files: list) -> tuple[int, int]:
    """上传时若带了 start/end（表单或 query）就用它，否则取第一个证据页簇。"""
    start_token = request.form.get("start") or request.args.get("start")
    end_token = request.form.get("end") or request.args.get("end")
    if start_token is not None or end_token is not None:
        return resolve_range(start_token, end_token)
    return _initial_range(files)


@app.post("/recovery/upload")
@app.post("/recovery/analyze")
def recovery_upload():
    pairs, file_errors = _pick_recovery_files()
    if file_errors:
        return _recovery_fatal(file_errors)
    files = [parse_recovery_bytes(raw, name) for name, raw in pairs]
    sid = _store_recovery_session(files)
    try:
        start, end = _initial_range_from_request(files)
    except RangeError as exc:
        return _recovery_fatal([str(exc)], status=400)
    report = analyze_range(files, start, end)
    sess = _get_recovery_session(sid)
    if sess is not None:
        sess["last_start"], sess["last_end"] = start, end
    ctx = _recovery_ctx(sid, files, report, source="upload")
    return _render_recovery(ctx)


def _recovery_workbench(sid: str, start_token: object = None, end_token: object = None):
    """加载会话并按给定范围（缺省用会话上次范围）渲染工作台。"""
    sess = _get_recovery_session(sid)
    if sess is None:
        return _recovery_fatal(
            ["恢复会话不存在或已过期（会话保留 1 小时、最多 32 个），请重新上传两份读回档。"],
            status=404,
        )
    try:
        if start_token is not None or end_token is not None:
            start, end = resolve_range(start_token, end_token)
        else:
            start, end = sess["last_start"], sess["last_end"]
    except RangeError as exc:
        return _recovery_fatal([str(exc)], status=400)
    report = analyze_range(sess["files"], start, end)
    sess["last_start"], sess["last_end"] = start, end
    return _render_recovery(_recovery_ctx(sid, sess["files"], report))


@app.get("/recovery/s/<sid>")
def recovery_session(sid: str):
    return _recovery_workbench(
        sid, request.args.get("start"), request.args.get("end")
    )


@app.post("/recovery/range/<sid>")
def recovery_range_post(sid: str):
    """表单方式反复切换范围（与 GET /recovery/s/<sid> 等价，便于无 JS 表单提交）。"""
    return _recovery_workbench(
        sid, request.form.get("start"), request.form.get("end")
    )


@app.get("/recovery/download/<sid>")
def recovery_download(sid: str):
    sess = _get_recovery_session(sid)
    if sess is None:
        from flask import abort

        abort(404, description="恢复会话已过期，请重新上传两份读回档")
    try:
        start, end = resolve_range(
            request.args.get("start", sess["last_start"]),
            request.args.get("end", sess["last_end"]),
        )
    except RangeError as exc:
        return Response(str(exc), status=400, mimetype="text/plain; charset=utf-8")
    report = analyze_range(sess["files"], start, end)
    if not report.backup_pages:
        return Response(
            "所选页范围内没有 256 字节齐全且同址无冲突的页，"
            "无可收录的恢复备份 HEX；请改选范围或对标出的页补读。",
            status=409,
            mimetype="text/plain; charset=utf-8",
        )
    response = app.response_class(report.hex_bytes, mimetype="application/octet-stream")
    response.headers["Content-Disposition"] = (
        'attachment; filename="readback_recovery_backup.hex"'
    )
    response.headers["X-HEX-Size"] = str(report.hex_size)
    response.headers["X-RECOVERY-BACKUP-PAGES"] = str(report.backup_count)
    return response


@app.get("/recovery/demo/<key>")
def recovery_demo(key: str):
    loaded = _load_recovery_scenario(key)
    if loaded is None:
        return _recovery_fatal([f"未知的读回恢复样例：{key}"], status=404)
    files, scenario = loaded
    sid = _store_recovery_session(files)
    start, end = _initial_range(files)
    target = f"/recovery/s/{sid}?start=0x{start:04X}&end=0x{end:04X}"
    return redirect(target, code=302)


@app.post("/api/recovery/upload")
@app.post("/api/recovery/analyze")
def api_recovery_upload():
    """JSON 上传两份读回档，返回会话与初始范围（默认首个页簇）的完整判定。

    可选表单/query 字段 ``start``/``end``（十六进制页首）或 ``start_page``/
    ``end_page``（页号）指定首次判定范围；之后用 ``/api/recovery/range`` 反复切换。
    """
    pairs, file_errors = _pick_recovery_files()
    if file_errors:
        return jsonify(ok=False, errors=file_errors), 400
    files = [parse_recovery_bytes(raw, name) for name, raw in pairs]
    sid = _store_recovery_session(files)
    try:
        if request.form.get("start") or request.form.get("end") or request.args.get("start") or request.args.get("end"):
            start, end = resolve_range(
                request.form.get("start") or request.args.get("start"),
                request.form.get("end") or request.args.get("end"),
                request.form.get("start_page") or request.args.get("start_page"),
                request.form.get("end_page") or request.args.get("end_page"),
            )
        elif request.form.get("start_page") or request.form.get("end_page"):
            start, end = resolve_range(
                start_page=request.form.get("start_page"),
                end_page=request.form.get("end_page"),
            )
        else:
            start, end = _initial_range(files)
    except RangeError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    sess = _get_recovery_session(sid)
    if sess is not None:
        sess["last_start"], sess["last_end"] = start, end
    report = analyze_range(files, start, end)
    url = f"/recovery/download/{sid}?start=0x{start:04X}&end=0x{end:04X}"
    return jsonify(
        ok=True,
        session_id=sid,
        files=[f.summary_dict() for f in files],
        clusters=report.clusters,
        range={"start": start, "end": end,
               "start_hex": f"0x{start:04X}", "end_hex": f"0x{end:04X}"},
        report=report.to_dict(download_url=url),
    ), 200


@app.route("/api/recovery/range", methods=["GET", "POST"])
def api_recovery_range():
    """同一会话上反复查询页范围；JSON 体、表单或 query 参数均可。

    范围字段：``start``/``end`` 为十六进制页首地址（字符串）或整数绝对页首；
    也可用 ``start_page``/``end_page`` 给页号（从 0 起）。
    """
    if request.method == "GET":
        data = request.args
    else:
        data = request.get_json(silent=True)
        if not data:
            data = request.form
    sid = data.get("session_id") or data.get("sid")
    sess = _get_recovery_session(sid)
    if sess is None:
        return jsonify(ok=False, error="恢复会话不存在或已过期，请重新上传两份读回档"), 404
    try:
        start, end = resolve_range(
            data.get("start"),
            data.get("end"),
            data.get("start_page"),
            data.get("end_page"),
        )
    except RangeError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    report = analyze_range(sess["files"], start, end)
    sess["last_start"], sess["last_end"] = start, end
    url = f"/recovery/download/{sid}?start=0x{start:04X}&end=0x{end:04X}"
    return jsonify(ok=True, session_id=sid, report=report.to_dict(download_url=url)), 200


@app.get("/api/recovery/session/<sid>")
def api_recovery_session(sid: str):
    sess = _get_recovery_session(sid)
    if sess is None:
        return jsonify(ok=False, error="恢复会话不存在或已过期"), 404
    files = sess["files"]
    return jsonify(
        ok=True,
        session_id=sid,
        files=[f.summary_dict() for f in files],
        clusters=suggested_clusters(files),
        last_range={
            "start": sess["last_start"],
            "end": sess["last_end"],
            "start_hex": f"0x{sess['last_start']:04X}",
            "end_hex": f"0x{sess['last_end']:04X}",
        },
    ), 200


@app.get("/api/recovery/demo/<key>")
def api_recovery_demo(key: str):
    loaded = _load_recovery_scenario(key)
    if loaded is None:
        return jsonify(ok=False, error=f"unknown recovery scenario {key}"), 404
    files, _scenario = loaded
    sid = _store_recovery_session(files)
    start, end = _initial_range(files)
    report = analyze_range(files, start, end)
    url = f"/recovery/download/{sid}?start=0x{start:04X}&end=0x{end:04X}"
    return jsonify(
        ok=True,
        session_id=sid,
        files=[f.summary_dict() for f in files],
        clusters=report.clusters,
        range={"start": start, "end": end,
               "start_hex": f"0x{start:04X}", "end_hex": f"0x{end:04X}"},
        report=report.to_dict(download_url=url),
    ), 200


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    app.run(host="0.0.0.0", port=port, threaded=True)


if __name__ == "__main__":
    main()
