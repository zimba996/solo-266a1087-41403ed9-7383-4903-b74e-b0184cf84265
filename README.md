# 温度记录仪参数配包工具（Flask · 离线）

维修员更换温度记录仪参数前，需要知道**要擦哪些 256 字节页**，避免擦掉同页的其他数据。
本工具上传「闪存读回档」和「参数补丁」两份 Intel HEX（只含 `00` 数据、`01` EOF、`04` 扩展线性地址记录），
按绝对地址比对，自动判定擦页、生成擦写清单与可下载的配包 HEX，并在服务端完成模拟擦写回读。

- 纯离线：页面无任何 CDN / 外部资源，CSS 本地提供，服务端只依赖 Flask（容器内另用 gunicorn）。
- 严格报错：校验和错误、地址重叠、截断/非法记录一律标明**文件名 + 行号**；补丁地址缺原值报出**绝对地址**；
  待擦页读回缺字节报出**首个缺口地址**。任何错误存在时**不生成下载**。
- 页面直接列出：**擦除页地址**、**要写入的数据字节数**、**下载的 Intel HEX 文件大小**。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

镜像内已烘焙 `samples/` 样例；打开页面后可点样例卡片的「▶ 直接运行样例」，
或下载样例文件后用表单上传。健康检查：`curl http://localhost:8000/healthz` → `{"status":"ok"}`。

停止：`docker compose down`。

## 本地直接运行（无需 Docker）

```bash
python3 -m pip install --user -r requirements.txt   # 或在 venv 中安装
python3 -m app.server            # 监听 0.0.0.0:8000；可传端口参数：python3 -m app.server 8010
```

## 使用流程

1. 在记录仪上读出整片（或相关页）闪存，导出 Intel HEX → **闪存读回档**。
2. 准备参数补丁 HEX（只含 00/01/04；跨 64 KiB 用 04 记录切换高 16 位）→ **参数补丁**。
3. 页面上传两份文件，点「比对并生成配包」。
4. 检查结果页：
   - 擦除页地址（如 `0x0000`、`0xFF00`、`0x10000`）——烧录前先按这些页执行整页擦除；
   - 写入数据字节数与下载 HEX 文件大小；
   - 逐页清单（擦页写回完整 256 B 目标镜像；免擦页只写改动字节）；
   - 模拟擦写回读结果。
5. 点「下载配包 Intel HEX」，按清单擦页后烧入该 HEX。

## 判定规则

| 规则 | 实现 |
|---|---|
| 绝对地址 | `04` 记录数据作为高 16 位基址，与 `00` 记录的 16 位地址相加（Python 大整数，天然覆盖跨段） |
| 页大小 | 256 B，页起始 = `addr & ~0xFF` |
| 何时擦页 | 页内任一改动字节存在 `new & ~old != 0`（有位要从 0 改成 1）。NOR 闪存不擦除只能 1→0 |
| 擦后状态 | 整页 `0xFF`；待擦页必须 256 字节全部在读回档中，否则报最小缺失地址（首个缺口） |
| 擦页写什么 | 写回**整页目标镜像**：补丁地址取新值，其余 256 个地址取读回原值 → 同页其他数据不丢 |
| 免擦页写什么 | 只写发生变化且满足 `new & ~old == 0` 的字节（连续字节合并为数据记录，不跨 64 KiB） |
| 生成 HEX | 32 B/记录，跨 64 KiB 自动插 `04`，末尾 `01` EOF，校验和全部重算 |
| 模拟回读 | 先按擦页清单把页置 FF，再把生成 HEX 的数据字节写入模拟内存，逐地址核对：补丁=新值、其余=原值 |

## 错误与拦截

- 解析期（每份文件独立逐行收集，可一次看到全部问题）：
  - 校验和错误 → `文件名 第 N 行`，并给出正确校验字节；
  - 地址重叠 → 标明当前记录行与先前重叠记录行、重叠区间；
  - 截断 → 行内声明长度与实际十六进制字符不符、行不完整；文件缺 `01` EOF 也按尾部截断报最后一行；
  - 非十六进制字符、缺 `:`、不支持的记录类型（如 `02/03/05`）、04 长度非 2 等。
- 语义期：
  - 补丁地址在读回档不存在 → `补丁地址 0x........（补丁第 N 行）…没有对应原值`；
  - 待擦页读回有缺口 → 文件名 + 页地址 + **首个缺口地址** + 缺失字节数。
- 只要存在任一问题：HTML 结果页显示红色错误清单且**没有下载按钮/令牌**；
  JSON 接口返回 `422`。下载令牌仅在规划与模拟全部通过后写入进程内注册表（1 小时 TTL、最多 32 个）。

## HTTP 接口

| 方法/路径 | 说明 |
|---|---|
| `GET /` | 上传页（也接受 `POST /` 或 `POST /analyze` 的 multipart 上传） |
| `POST /analyze` | 表单字段 `readback`、`patch`（兼容 `readback_file/flash_readback/patch_file/param_patch` 等字段名及按顺序的前两个文件），返回结果/错误 HTML |
| `GET /demo/<key>` | 直接运行内置样例：`cross64` / `truncated` / `gap` / `checksum` / `overlap` |
| `GET /samples/<file>` | 下载 `samples/` 内白名单样例文件 |
| `GET /download/<token>` | 下载成功配包 HEX（`Content-Disposition: attachment`，`X-HEX-Size` 为字节数） |
| `POST /api/analyze` | 同上传，返回 JSON；成功 `200`，有错误 `422`（含 `errors[].file/line/kind/address`） |
| `GET /api/demo/<key>` | 样例的 JSON 结果 |
| `GET /healthz` | 健康检查 |

JSON 成功响应关键字段：`ok`、`erase_pages[].hex`、`inplace_pages`、`page_plans[]`、`changes[]`、
`write_byte_count`、`hex_size`、`hex_size_kib`、`simulation`、`download_url`。

## 目录结构

```
app/
  hexintel.py        # Intel HEX 解析（00/01/04 校验）、错误定位、HEX 生成
  planner.py         # 绝对地址比对、擦页判定、清单生成、模拟擦写回读
  server.py          # Flask 路由、样例、下载令牌、JSON API
  templates/index.html
  static/app.css
samples/             # 5 组样例（3 个必需场景 + 校验和/重叠）
scripts/make_samples.py   # 确定性再生成样例
scripts/verify_delivery.py # 交付前 30 项端到端自检
tests/                # 26 个 pytest 用例
Dockerfile / docker-compose.yml / requirements.txt
DELIVERY.md          # 交付说明：需求对照、实测结果、未完成项
```

## 测试与自检

```bash
python3 -m pytest tests/ -v          # 26 个用例
python3 scripts/verify_delivery.py  # 30 项规则 + HTTP + 独立模拟闭环
```

最近一次实测结果见 `DELIVERY.md`。
