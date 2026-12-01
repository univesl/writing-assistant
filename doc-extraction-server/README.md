# doc-extraction 公文解析服务

> **维护须知（请先读）**
> - 本目录位于 `univesl/writing-assistant` 仓库内，但与仓库里的 writing-assistant 分开维护：**只改 `doc-extraction-server/`，只推 `dev` 分支**，不要动仓库里的其他目录。
> - 线上服务在 **10.212.84.148 的 `/root/doc-extraction`**（Docker Compose，对外地址 `https://85af8f.xhang.buaa.edu.cn:52811`），部署与更新方式见第 3 节；那里的 `VERSION` 文件记录当前部署的提交号。
> - **不要在服务器上另建仓库或直接改代码**：先在本仓库改好、测试、推送，再按第 3 节打包部署。服务器上的 `.env`、`.env.p2p` 含密钥，不入库。
> - A800 上的 `doc-extract` screen 会话是旧版本副本，已不接收外部请求，排查问题请看新服务器。

无状态的公文解析微服务，对外提供三类能力：

1. **内容检查**（`file-guard` / `text-guard`）：解析文件 → 原文交给上游二合一检查接口（敏感 + 不规范表述 + 错别字），**响应原样透传**给调用方，不增删改任何字段；
2. **公文字段提取**（`extractions`）：LLM 从解析正文中提取 12 项标准字段（文件标题、来文单位、来文字号、原文日期等）；
3. **文件解析**：PDF / DOCX / MD / TXT → 纯文本（逐字符保真，不引入转义符或 Markdown 标记）。

接口契约（对接调用方）详见 [API.md](API.md)。

---

## 1. 依赖

### 系统依赖

| 依赖 | 必需性 | 安装 | 用途 |
|------|--------|------|------|
| Python 3.11–3.12 | 必需 | — | 运行时 |
| python3-venv | 建虚拟环境需要 | `apt install python3-venv` | Ubuntu 系统默认不带 |
| **pandoc** | 必需（DOCX 解析） | `apt install pandoc` | DOCX → 纯文本 |

### Python 依赖（`pip install -r requirements.txt`）

| 包 | 用途 |
|----|------|
| fastapi / uvicorn / pydantic | Web 框架与服务 |
| python-multipart | 文件类请求体解析 |
| requests | 调用上游服务 |
| python-dotenv | 加载 .env 配置 |
| PyMuPDF（fitz） | PDF 页面渲染（首页收文章区域截图，供 VLM 识别） |

> 首页收文章识别走远程 VLM（GLM5.3-Flash 视觉），无需本地 OCR 模型，详见下文 OCR 章节。
> 跑单元测试另需 `pip install httpx`（fastapi TestClient 依赖）。

### 外部服务依赖（部署服务器需网络可达，地址配在 `.env`）

| 用途 | 协议 | 说明 |
|------|------|------|
| 内容检查 | HTTPS | 二合一接口（敏感+不规范+错别字），结果透传 |
| PDF 解析 | HTTPS | MinerU 服务（PDF → Markdown） |
| 字段提取 LLM | HTTPS | OpenAI 兼容 /chat/completions，**需支持流式（stream）**——非流式长请求会被网关 60s 超时掐断 |

自签证书环境若报 SSL 错误，将 CA 证书加入系统信任库（`update-ca-certificates`）。

---

## 2. 代码功能与结构

### 数据流

```
text-guard（批量文本）
    │ {自定义id: 文本}，逐条
    ├──────────────────────────────→ 内容检查(二合一) ──原样──→ 响应
    │
file-guard（文件）
    │ 解析(见下) → 纯文本 ──────────→ 内容检查(二合一) ──原样──→ review 字段
    │（parsed_content 一并返回，作 issues 位置锚定基准）
    │
extractions（字段提取）
    │ 解析 → 纯文本 ──(首页抬头OCR补充，可选)──→ LLM 流式提取 → 11 项字段
```

文件解析分流：**PDF** → MinerU（markdown）→ 清洗为纯文本（还原转义、剥离 markdown 标记、表格转制表符行），并行做首页左上角 OCR；**DOCX** → pandoc `-t plain --wrap=none`（保真）+ ASCII 表格还原；**TXT/MD** → 直接读取（UTF-8/GB18030 自动识别）。

### 目录与模块职责

```
doc-extraction-server/
├── start.sh / start-screen.sh        # 启动脚本（前台 / screen 后台），读 .env
├── .env.example                      # 配置模板（变量说明见注释）
├── requirements.txt
├── API.md                            # 对外接口文档
└── app/
    ├── extractor_main.py             # FastAPI 入口：加载 .env、CORS、健康检查、异常处理
    ├── schemas.py                    # 请求/响应模型（review 为 dict——透传不固定字段）
    ├── routers/
    │   └── official_document_extractions.py   # 三个接口的路由与入参校验
    └── services/
        ├── official_document_extractor.py     # 编排核心：
        │        ├─ call_all_check()     内容检查调用（3 次退避重试），响应原样返回
        │        ├─ extract_from_base64() 字段提取编排（临时文件、并发解析+OCR）
        │        └─ guard_file_from_base64() 文件审查编排（临时文件，用后即删）
        ├── document_processor.py      # 解析分流 + 字符保真（strip_markdown_escapes /
        │                              #   strip_markdown_syntax / flatten_ascii_tables）
        ├── field_extractor.py         # LLM 字段提取：流式调用聚合（UTF-8 显式解码）、
        │                              #   精简 prompt、429/5xx/超时/空结果重试、流内总预算
        ├── glm_upstream.py            # GLM 上游公共：reasoning_effort（关思考）、熔断
        ├── request_context.py         # 请求 rid（访问日志与各业务日志串联）
        ├── mineru_service.py          # MinerU 客户端（提交任务→轮询→取 markdown）
        └── region_ocr.py              # PDF 首页收文章 VLM 识别（收文编号），失败自动降级
ops/
├── watchdog.sh                        # 看门狗：会话不在/健康检查连续失败时重启
├── daily_report.py                    # 每日巡检报告（只读日志）
├── rotate_log.sh                      # 日志按月归档
└── crontab.txt                        # 以上三项的定时任务
```

### 关键设计点

| 设计 | 原因 |
|------|------|
| 内容检查纯透传（`return response.json()`） | 调用方所见即上游所得；上游字段演进无需改本服务 |
| DOCX 用 pandoc plain 而非 markdown | markdown 输出会给 `_ @ "` 等加转义、把弯引号降级为直引号、粗体变 `**`，污染检查结果 |
| MinerU 输出清洗 | 同上：markdown 标记/转义/HTML 实体/管道表格需剥离为纯文本 |
| 字段提取用流式 | 上游网关对非流式请求 60s 超时，LLM 深度思考会被 504 掐断；流式只限读间隔 |
| 流式响应显式 `response.encoding="utf-8"` | SSE 不带 charset 时 requests 按 latin-1 解码，中文全乱码导致字段匹配失败 |
| 上传文件走系统临时目录、请求结束即删 | 服务承诺不留存用户数据 |

---

## 3. Docker 部署（推荐；新服务器 10.212.84.148 现网用法）

宿主机要求：Docker ≥ 20 + Compose v2。目录 `/root/doc-extraction`（做法同该机 `/root/rerank`）。

```bash
cd /root/doc-extraction
# 目录内容：Dockerfile、docker-compose.yml、requirements.txt、app/、deploy/、.env（权限 600）
docker compose up -d --build doc-extraction
docker logs -f doc-extraction            # 看到 Uvicorn running 即成功
curl http://127.0.0.1:8050/api/health
```

要点：
- `.env` 由 compose 注入（镜像不含密钥）；`PYTHON_BIN`、`LOG_FILE` 两项在容器里无效，不用写。
- 容器仅绑定回环 8050，外部经 p2p 隧道访问。
- 日志用 `docker logs doc-extraction`，由 Docker 自动轮转（daemon 配置 50m×3），无需日志归档脚本。
- 进程崩溃或机器重启由 `restart: unless-stopped` 自动拉起，无需 `ops/watchdog.sh`（那是 A800 screen 部署用的）。
- 基础镜像、apt/pip 源可用构建参数覆盖：`--build-arg BASE_IMAGE=… APT_MIRROR=… PIP_INDEX_URL=…`。

### 对外隧道（p2p-proxy）与入口切换

对外地址 `https://85af8f.xhang.buaa.edu.cn:52811` 由 `p2p-proxy` 提供。**同一个 clientId 同一时间只能在一台机器上运行**。
二进制 `deploy/p2p/p2p-proxy` 和凭据 `.env.p2p`（`P2P_CLIENT_ID`、`P2P_MACHINE_CODE`，权限 600）不入库，部署时单独拷贝。

```bash
# 切到本机：先停旧机器上的代理（及其看门狗），再执行
docker compose --profile tunnel up -d --build p2p-proxy
curl -sk https://85af8f.xhang.buaa.edu.cn:52811/api/health

# 切回旧机器（回滚）：
docker compose --profile tunnel stop p2p-proxy     # 然后在旧机器上启动它的代理
```

注意：`p2p-proxy` 与 `doc-extraction` 共用网络命名空间。**重建 `doc-extraction` 容器后要顺带重启代理**：
`docker compose --profile tunnel up -d --build`（两个一起），或 `docker restart doc-extraction-p2p`。

### 更新代码

```bash
# 在代码仓库所在机器上打包指定版本，传到本机 /root/doc-extraction 后：
docker compose --profile tunnel up -d --build      # 未启用隧道时去掉 --profile tunnel
cat VERSION                                         # 当前部署的提交号
```

## 4. 直接部署（venv，不用 Docker 时）



```bash
cp .env.example .env    # 填写 FIELD_EXTRACTION_API_KEY 等必填项
./start-screen.sh       # screen 后台运行（推荐）
./start.sh              # 或前台运行
curl http://127.0.0.1:8050/api/health   # 验证
```

默认 `0.0.0.0:8050`；`PYTHON_BIN`/`PORT`/`HOST`/`LOG_FILE` 可在 `.env` 覆盖（默认 `python3` / `8050` / `./doc-extract.log`）。

OCR 可调参数：`OCR_TOP_LEFT_REGION`（归一化区域，默认 `0,0,0.85,0.20`）、`OCR_RENDER_SCALE`（渲染倍率，默认 3）。

## OCR（首页收文章识别，VLM）

PDF 解析时对**首页顶部**做区域识别（收文登记章的 From/To、手写收文编号等）。
「收文日期」自 2026-11-29 起**暂不识别**、固定返回空（需求样例中无此字段；原来源是传真头的 `Date:` 行，无传真头时易误识别）。需要时设 `RECEIPT_DATE_ENABLED=true` 恢复。
MinerU 正文**不包含**收文章区域，收文编号只来自这里；按要求收文编号**原样采用视觉识别结果，不做校正**。

- 引擎：**GLM5.3-Flash 视觉能力**（beflops 平台，与字段提取同体系）；
- 依赖：只需 PyMuPDF 渲染截图；**无需本地 OCR 模型**；
- 配置：`.env` 中 `VLM_API_URL` / `VLM_API_KEY` / `VLM_MODEL` 必填；
- 失败自动降级：VLM 不可用时返回空补充（带 1 次重试），不影响主流程；并发上限 `VLM_MAX_CONCURRENCY`（默认 4）；
- 可调参数：`OCR_TOP_LEFT_REGION`（归一化区域，默认 `0,0,0.85,0.20`）、`OCR_RENDER_SCALE`（渲染倍率，默认 3）

### 关于模型思考（重要）

GLM5.3-Flash 默认会长时间"思考"，思考计入 max_tokens，曾导致空结果、超时（2026-11）。
实测该网关**忽略** `chat_template_kwargs.enable_thinking=false`、`thinking.type=disabled`、`reasoning_effort=none`，
只有 **`reasoning_effort: "low"`** 生效（思考由数百~上万 token 降到几十）。由环境变量控制，设为空串即不传：
`FIELD_EXTRACTION_REASONING_EFFORT`（字段提取，默认 low）、`VLM_REASONING_EFFORT`（收文章识别，默认 low）。
日志中 `reasoning_tok` 若重新变大（>500），说明平台行为变了，需要重新测试参数。

---

## 5. 测试

```bash
pip install httpx
python -m unittest discover tests -v    # 契约测试为 mock 上游，无需外部服务
```

## 6. 数据说明

**无本地数据留存**：上传文件写入系统临时目录、请求结束即删除；无数据库。仓库中不含任何解析数据文件。

## 7. 运维（A800 现网：screen 部署）

| 事项 | 操作 |
|------|------|
| 启动 / 重启 | `./start-screen.sh`（结束并重建 screen 会话 `doc-extract`，中断数秒；p2p 代理会话 `p2p-doc-extract` 不受影响） |
| 健康检查 | `curl http://127.0.0.1:8050/api/health` |
| 服务日志 | `~/logs/wa-doc-extract.log`（约 200K/月；需要时手动 `ops/rotate_log.sh` 归档） |
| 看门狗日志 | `~/logs/doc-extract-watchdog.log` |
| 每日巡检报告 | `~/logs/doc-extract-reports/YYYY-MM-DD.txt`（手动：`python ops/daily_report.py --date 2026-11-29`） |
| 定时任务 | 线上已装：看门狗（每 5 分钟 + 开机 @reboot）。每日报告、日志归档为可选未安装，见 `ops/crontab.txt`（可手动运行） |
| p2p 代理重启脚本 | `~/tools/start-p2p-doc-extract.sh`（含隧道凭据，**不入库**） |

日志行格式（同一请求的各行 `rid` 相同）：

```
[访问]     时间 POST /api/documents/extractions -> 201 5782ms rid=1f6e5ea0 size=196KB
[收文章]   时间 rid=1f6e5ea0 attempt=1 http=200 total=0.8s finish=stop reasoning_tok=1 ...
[字段提取] 时间 rid=1f6e5ea0 attempt=1 http=200 ttfb=0.4s total=1.3s finish=stop reasoning_tok=29 ...
[提取结果] 时间 rid=1f6e5ea0 type=pdf content_len=1079 filled=9/12 ocr=ok error=None
[内容检查] 时间 rid=... attempt=1 http=200 total=2.1s text_len=173
[GLM熔断]  时间 上游连续失败 3 次，暂停调用 30s
```

排查顺序：先看每日报告 → 按 rid 在服务日志里 grep 整条链路。`finish=length`、`over_budget=1`、`reasoning_tok` 很大都指向上游模型思考失控。
