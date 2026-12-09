# 交付说明：温度记录仪参数配包工具（Flask 离线页）

交付时间：2026-12-08　交付目录：`/workspace`（git 仓库 `main`，初始提交之外新增本应用全部文件）

## 一、做了什么

从零实现了一个纯离线 Flask 配包页，覆盖“上传两份 Intel HEX → 绝对地址比对 → 擦页判定 → 校验拦截 →
清单生成 → 模拟擦写回读 → 下载配包 HEX”的完整闭环，并提供 Docker Compose 启动与 5 组样例
（题目要求的跨 64 KiB、尾部截断、待擦页缺口各一组，另加校验和、地址重叠两组错误样例）。

新增/编写的文件：

| 文件 | 作用 |
|---|---|
| `app/hexintel.py` | Intel HEX 逐行解析（仅 00/01/04）、校验和/重叠/截断/类型校验，错误带文件名+行号；HEX 生成器（32 B/记录、跨 64 KiB 自动插 04、重算校验和、EOF） |
| `app/planner.py` | 绝对地址比对；补丁缺原值逐地址报错；256 B 页分组；`new & ~old ≠ 0` 的 0→1 位判定擦页；待擦页完整性与首个缺口；擦页写回整页镜像、免擦页只写改动字节；模拟擦写回读 |
| `app/server.py` | Flask 路由：`GET /`、`POST /analyze`（同时挂 `/`）、`/demo/<key>`、`/samples/<f>`、`/download/<token>`、`/api/analyze`、`/api/demo/<key>`、`/healthz`；进程内下载令牌注册表；兼容多种上传字段名 |
| `app/templates/index.html`、`app/static/app.css` | 中文页面：上传表单、错误清单（文件/行号/地址标签）、三张统计卡（擦除页地址、写入字节数、HEX 文件大小）、逐页清单表、改动明细表、模拟回读结果、下载按钮、样例区、规则说明；无任何外部资源 |
| `samples/*.hex`（10 个）+ `samples/README.md` | 5 组确定性样例及预期说明 |
| `scripts/make_samples.py` | 仅用标准库重新生成全部样例 |
| `scripts/verify_delivery.py` | 交付前 30 项自检（规则断言 + Flask test client HTTP 全链路 + 对下载 HEX 重新解析并独立执行擦/写/回读） |
| `tests/`（3 个文件，26 用例）+ `pytest.ini` | 解析器、规划器、HTTP 端到端测试 |
| `Dockerfile`、`docker-compose.yml`、`requirements.txt`、`.dockerignore`、`.gitignore`、`README.md` | 容器化与使用文档 |

## 二、需求对照检查

| # | 需求 | 实现位置 | 验证方式与结果 |
|---|---|---|---|
| 1 | Flask 离线配包页，上传读回档+补丁，HEX 只含 00/01/04 | `app/server.py`、`app/hexintel.py:parse_hex_text`（`ALLOWED_TYPES`，其他类型报 `record-type` 带行号） | pytest `test_unsupported_record_type_rejected_with_line`；页面与 CSS 均本地，无 CDN |
| 2 | 按绝对地址比对；补丁地址缺原值报出该地址 | `planner.plan_update` 第 1 步；错误 kind=`missing-original`，含 `address` 与补丁行号 | `test_missing_patch_original_reports_address`；verify 第 5 节 JSON 断言 |
| 3 | 每页 256 B；有 0→1 位才擦整页；擦后 FF | `PAGE_SIZE=256`；`up_mask = new & (~old) & 0xFF`，非 0 即 `needs_erase`；模拟中整页置 `0xFF` | `test_bit_direction_erase_vs_inplace`、`test_erase_then_full_rewrite_preserves_neighbor_bytes` |
| 4 | 待擦页须完整读回，缺字节报首个缺口 | 擦页前扫描 `range(page,page+256)`，`missing[0]` 即最小缺口 | gap 样例：报 `gap_readback.hex` 待擦页 `0x0000` 缺 64 B、首个缺口 **`0x0040`**；`test_gap_sample_reports_first_gap_address` |
| 5 | 擦写后参数=新值、其余保留原值；免擦页只写改动字节 | 擦页写完整 256 B 目标镜像（补丁取新值、其余取 `rb`）；免擦页 `write_map` 仅变化字节 | cross64 独立回读 1024 地址 0 不一致；7 个参数点全部为新值；其余 1017 字节全部等于原值 |
| 6 | 校验和错误/地址重叠/截断标明文件和行号 | `hexintel.Issue(filename,line,kind)`；页面标签与 JSON `errors[].file/line` | checksum 样例→`checksum_patch.hex 第 2 行`（正确 0xBB/实际 0x00）；overlap→`overlap_readback.hex 第 2 行`（与第 1 行重叠）；truncated→`truncated_patch.hex 第 3 行` 截断+缺 EOF |
| 7 | 有错就不给下载 | 任一 parse/语义 issue → 不生成 token、页面无 `/download/` 链接；`/api/analyze` 返回 422 | 4 个错误样例上传后页面均无下载令牌（verify 逐项正则断言）；未知 token 返回 404 |
| 8 | 网页列出擦除页地址、写入数据字节数、下载 HEX 大小 | 结果页三张统计卡 + 擦除页芯片 + 下载按钮文案 | 真实 curl 页面含 `0x0000/0xFF00/0x10000`、`770 字节`、`1868 字节`；下载响应 `Content-Length: 1868`、`X-HEX-Size: 1868` |
| 9 | Docker Compose 启动 | `Dockerfile`（python:3.12-slim + gunicorn，`app.server:app`，含 HEALTHCHECK）、`docker-compose.yml`（`8000:8000`） | 用与 Docker CMD 完全相同的 `python3 -m gunicorn -w 1 --threads 4 -b 0.0.0.0:8000 app.server:app` 本机启动并 curl 通过（见下“实测”）；**本沙箱无 docker 运行时，未实际构建镜像**（见未完成项） |
| 10 | 附跨 64 KiB、尾部截断、待擦页缺口样例 | `samples/cross64_*`、`truncated_*`、`gap_*`，页面样例卡片与 `/demo/<key>` | 三组场景全部实测符合预期（见下） |
| 11 | 交付前对照需求检查、模拟擦写回读、说明结果与未完成项 | `scripts/verify_delivery.py` + 本文件 | 30/30 通过；pytest 26/26 通过 |

## 三、实测结果（本环境真实执行）

环境：Linux 容器（Python 3.11.2），用户级安装 Flask 3.0.3、pytest 8.3.3、gunicorn 23.0.0；
沙箱内**没有 docker / docker compose 命令，也没有 `/var/run/docker.sock`**。

1. 单元/集成测试：`python3 -m pytest tests/` → **26 passed**（解析 9、规划 7、HTTP 10）。
2. 交付自检：`python3 scripts/verify_delivery.py` → 退出码 0，**合计 30 项检查通过 30、失败 0**。
3. 真实 WSGI 服务：以 Dockerfile 同款 gunicorn 命令（`python3 -m gunicorn -w 1 --threads 4 -b 0.0.0.0:8000 app.server:app`）
   在 `0.0.0.0:8000` 临时启动并完成下列 curl 实测，核验结束后已停止该进程、清理缓存：
   - `GET /healthz` → `{"status":"ok"}`；`GET /` → 200；`/static/app.css` → 200（12032 B）。
   - 标准字段上传 cross64：`POST /analyze` → 200，页面显示擦除页芯片
     `0x0000`（十进制 0）、`0xFF00`（65280）、`0x10000`（65536），
     写入 **770** 字节，HEX 文件 **1868** 字节（27 行）。
   - `GET /download/<token>` → 200，`Content-Type: application/octet-stream`、
     `Content-Disposition: attachment; filename="temperature_recorder_config.hex"`、
     `Content-Length: 1868`、`X-HEX-Size: 1868`。
   - 把**实际 curl 下载到的** `/tmp/downloaded.hex` 重新用本工具解析（合法、770 数据字节、EOF 在第 27 行），
     独立执行“擦 3 页→写 HEX→回读”，对 1024 个读回地址比对：**mismatches = []**；
     7 个参数点回读值 `0x0010=0x34、0x0100=0xC0、0x0101=0x07、0xFFF4=0x01、0xFFF6=0x81、0x10008=0x55、0x10009=0x7F` 全部正确。
   - 错误场景真实上传：truncated 页含 `truncated_patch.hex`、`第 3 行`、截断描述且页面 `/download/` 计数为 0；
     `/demo/gap` 含“首个缺口地址为 0x0040”；checksum/overlap 分别定位第 2 行；
     `POST /api/analyze` gap 返回 **422** 且 JSON `errors[0].address=64`。
   - 字段兼容性：别名 `readback_file/patch_file` 上传 gap 正常拦截；两个同名字段 `file` 上传 checksum 走顺序回退也正确定位第 2 行。
4. 样例关键数字（cross64）：擦页 3×256=768 B 整页写回 + 免擦页 2 B 改动 = **770 数据字节**；
   生成 HEX 25 条数据记录 + 1 条 `04`（upper=1，跨段时插入）+ 1 条 EOF = 27 行、**1868 字节**。

核验脚本输出摘要（`/tmp/final_verify.txt`）：

```
[PASS] cross64 擦除页恰为 0x0000/0xFF00/0x10000（跨 64KiB）
[PASS] cross64 写入字节数=770（3×256+2）
[PASS] cross64 HEX 文件大小=实际字节数=1868
[PASS] cross64 独立模拟擦写回读全部一致（1024 地址）
[PASS] cross64 七个参数点回读为新值 / 其余 1017 个读回字节全部保留原值
[PASS] truncated 检出截断且标明文件+第3行
[PASS] gap 报首个缺口 0x0040 且不出包
[PASS] checksum 标明 checksum_patch.hex 第 2 行
[PASS] overlap 标明 overlap_readback.hex 第 2 行
... HTTP 全链路 16 项 ...
合计 30 项检查，通过 30，失败 0
```

## 四、启动方式（交付后）

```bash
# 容器（题目要求方式）
docker compose up --build        # http://localhost:8000

# 或本机
python3 -m pip install -r requirements.txt
python3 -m app.server           # http://localhost:8000

# 自检
python3 -m pytest tests/
python3 scripts/verify_delivery.py
```

页面底部“内置样例”卡片可直接运行 5 个场景；三个必需样例也可在 `samples/` 中找到原始 HEX 自行上传。

## 五、未完成项与限制（如实说明）

1. **未在本沙箱实际执行 `docker compose up --build`**：环境内没有 docker CLI/daemon（`docker: command not found`，
   无 `/var/run/docker.sock`，且无 sudo/apt 权限安装）。已用与镜像启动命令逐字一致的 gunicorn 命令完成本机实测，
   并通过 Flask test client 覆盖全部路由；Dockerfile 仅依赖官方 `python:3.12-slim` 与 PyPI 上固定版本的
   Flask/gunicorn，在具备 Docker 与网络（或基础镜像/包缓存）的交付环境中可直接构建。
2. 未对接真实温度记录仪硬件/编程器；题目要求的“擦写并回读”以服务端确定性模拟完成，
   模拟严格按清单执行（擦页置 FF → 写入生成 HEX 的数据字节 → 逐地址比对），且核验脚本用独立于规划器的代码路径复算。
3. 下载令牌存于单进程内存（TTL 1 小时、上限 32 个），因此 Compose 刻意使用 `gunicorn -w 1`；
   若将来多副本部署，需把令牌/配包改为共享存储或改用签名令牌。当前离线单机维修场景不受影响。
4. 未做浏览器像素级截图校验（环境无浏览器）；页面为纯 HTML+本地 CSS、无 JS 依赖，
   已通过 HTTP 200/内容断言与 Jinja 渲染（含成功、四类错误、demo、404 各分支）验证。
5. 按常规交付约定，未执行 git commit（用户未要求）；全部改动均在工作区，可自行审阅后提交。
