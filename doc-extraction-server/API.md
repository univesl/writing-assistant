# 公文审查与字段提取接口文档

## 变更记录

| 日期 | 变更 | 调用方需要做什么 |
|------|------|------------------|
| 2026-11-30 | **时间节点**由"全部日期（分号分隔）"改为**只返回一个日期** | 按单个日期处理，不再按分号拆分 |
| 2026-11-30 | 新增字段 **收文类别**、**收文序号**（由收文编号拆分）；原 `收文编号` 保留不变。`fields` 由 12 项变为 14 项 | 需要分开展示时读取新字段；不需要则无须改动 |
| 2026-11-30 | `收文编号`、`收文序号` 中的括号统一为半角方括号 `[ ]`（此前可能出现 `()`、`〔〕` 等），并去掉空格 | 无 |
| 2026-11-30 | 无收文登记章的文件，`收文编号` 及两个拆分字段固定为空（此前个别情况下可能误填） | 无 |
| 2026-11-29 | **收文日期**暂不识别，固定返回空字符串（字段保留） | 无 |
| 2026-11-29 | 字段提取明显提速（短公文 1~2 秒，PDF 约 6 秒起） | 无 |

接口地址、请求格式、其余字段含义均未变化。

---

## 1. 基本信息

- **接口地址**: `https://85af8f.xhang.buaa.edu.cn:52811`
- **请求方式**: RESTful HTTP API
- **数据格式**: 请求/响应均为 JSON
- **文件内容**: Base64 编码传输
- **支持文件格式**: PDF、DOCX、Markdown、TXT
- **说明**: 服务使用自签名 HTTPS 证书，调用时需关闭证书校验（curl 加 `-k`，Python 加 `verify=False`）

内容审查包括三项能力：

1. 敏感内容和风险检测
2. 不规范表述检测
3. 错别字检测

上传文件在解析完成后立即删除，服务端不做留存。

### 接口一览

| 接口 | 方法 | 说明 |
|------|------|------|
| /api/documents/file-guard | POST | 文件内容审查（敏感 + 不规范表述 + 错别字） |
| /api/documents/text-guard | POST | 文本内容审查（同上，批量 key-value 形态） |
| /api/documents/extractions | POST | 公文字段提取（14 项标准字段） |
| /api/health | GET | 健康检查 |

---

## 2. 文件内容审查

### 接口

```txt
POST /api/documents/file-guard
```

接口接收文件，解析正文后交给内容检查服务，检查结果**原样返回**。

### 请求字段

| 字段 | 必填 | 类型 | 说明 |
|------|------|------|------|
| filename | 是 | string | 文件名（含扩展名） |
| content_base64 | 是 | string | 文件内容的 Base64 编码 |

### 成功响应（HTTP 200）

```json
{
    "filename": "公文.docx",
    "file_type": "docx",
    "content_length": 173,
    "parsed_content": "解析后的正文……",
    "review": { "……": "内容检查服务的完整原始返回，见第 4 节" }
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| filename | string | 原始文件名 |
| file_type | string | 文件类型：pdf、docx、markdown 或 text |
| content_length | integer | 解析后正文长度 |
| parsed_content | string | 解析后的正文，issues 位置的锚定基准（见第 5 节） |
| review | object | 内容检查结果，字段结构与内容检查服务返回完全一致（见第 4 节） |

### 错误响应

| 状态码 | 说明 |
|--------|------|
| 400 | 不支持的文件类型 |
| 422 | 参数校验失败 / 无效 Base64 / 文档解析失败 / 文本编码无法识别（TXT、MD 需为 UTF-8 或 GB18030） |
| 502 | 内容检查服务暂时不可用（已自动重试 3 次） |

---

## 3. 文本内容审查

### 接口

```txt
POST /api/documents/text-guard
```

接口接收批量文本（「调用方自定义 id → 待审文本」的映射），逐条交给内容检查服务，每个 id 下返回该条的**原始检查结果**。

### 请求

```json
{
    "id1": "请程书记签发",
    "id2": "请程记书签发，记要存档"
}
```

| 要求 | 说明 |
|------|------|
| 键（id） | 调用方自定义幂等键，响应原样带回作为 key；非空、长度 ≤64 |
| 值（文本） | 待审查文本，1-5000 字符 |
| 数量 | 最多 30 条 |

### 成功响应（HTTP 200）

```json
{
    "id1": { "……": "该条文本的完整原始检查结果，见第 4 节" },
    "id2": { "……": "同上" }
}
```

单条检查失败不影响其他条目，失败条目仅含 `{"error": "失败原因"}`。批量内各条并发检查，单条约 0.1~10 秒；客户端超时建议 ≥300 秒。

### 错误响应

| 状态码 | 说明 |
|--------|------|
| 422 | 参数校验失败（非 JSON 对象 / 空 body / 超过 30 条 / id 超长 / 文本为空或超过 5000 字符） |

---

## 4. 内容检查结果字段

审查类接口返回的检查结果（file-guard 的 `review`、text-guard 每个 id 下的对象）与内容检查服务的返回**完全一致**，主要结构如下：

| 字段 | 类型 | 说明 |
|------|------|------|
| has_issue | boolean | 是否发现任何问题 |
| nonstandard | object | 不规范表述检测结果子对象 |
| typo | object | 错别字/标点检测结果子对象 |
| summary | object | 统计信息：各类问题数、去重数（duplicates_removed）、冲突消解数（conflicts_resolved） |

子对象（nonstandard / typo）的公共字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| available | boolean | 该项检测是否完整执行 |
| issue_count | integer | 问题总数 |
| issues | array | 问题列表（已去重） |
| issues[].category / type | string | 问题分类（如"语法格式"） |
| issues[].original | string | 原始错误文本；恒等于 `解析正文[start:end]`，可用于定位自校验 |
| issues[].suggestion | string | 建议修改文本 |
| issues[].reason | string | 问题说明 |
| issues[].start / end | integer | 问题文本位置（字符偏移，含起点不含终点） |
| issues[].confidence | string | 置信度：high / medium / low |
| issues[].risk_level | string | 该条风险等级：如 low |
| issues[].risk_type | string | 风险大类：如 political_expression（政治表述）、general_text（一般文本） |
| issues[].checker | string | 检测器标识（如 document_rules=公文专用规则检测） |
| corrected_text | string | 该项检测的修正后全文。注意：**typo 与 nonstandard 的 corrected_text 各自独立**，分别只包含对应类别的修正，没有合并版全文 |
| model / analysis_mode | string | 引擎与检测模式（model_hybrid=模型+规则；rules_only=仅规则兜底） |
| upstream_warning | string/null | 降级提示；非 null 表示本次未做完整模型检测 |
| request_id | string | 该次检测的请求标识（排查用，每次调用不同） |
| latency_ms | integer | 该项检测耗时（毫秒） |
| document_checks_applied | boolean | 是否应用了公文专用规则检测（如机构名称规范核对） |

注：字段以上游内容检查服务实际返回为准，本服务原样透传、不增删改；新增字段会自动出现在响应中。

### 调用方处理要点

| 情形 | 处理建议 |
|------|----------|
| `original` 与 `suggestion` **相同**（如序号跳跃"三、→三、"） | 这是**位置标记型问题**（如编号连续性检查），表示该位置有结构性问题需人工处理——不是可直接替换的修正，界面应展示 `reason` 并引导用户检查该处，不要按"原文≠建议"过滤掉 |
| `suggestion` 为**空字符串** | 表示"需要修改但改法需人工确认"（如简称的规范写法有多种），应展示 `reason` 由用户决定，不要当作漏检过滤掉 |
| 同一位置多条 issues | 上游已跨类别去重，但仍可能保留不同类别的建议（同一处既有错别字又有名称规范问题），界面可按 `start/end` 位置合并展示 |
| 需要一份合并的修正全文 | 上游不提供合并版，请按各条 issues 的 `start/end` 在解析正文上自行应用修正（**按位置倒序应用**，避免前面的替换使后面偏移失效） |

**降级说明**：上游模型繁忙时返回 `analysis_mode: "rules_only"`（仅规则级检查，模型语义识别跳过，`upstream_warning` 带提示文案）。此时检查未完整完成，调用方应以"检查暂时不可用"提示用户而非"没有问题"；服务端已自动重试一次，仍降级则原样返回。

---

## 5. 位置定位说明

问题列表位于每条检查结果的 `typo.issues` 与 `nonstandard.issues` 中，其 `start/end` 基于**服务端解析后的正文**（text-guard 即该条传入的原文，file-guard 即返回的 `parsed_content`）。

**推荐做法**（file-guard）：以 `parsed_content` 为高亮/定位基准，并先做自校验：

```
parsed_content[start:end] === original
```

校验不成立时忽略该条位置信息。

**在原始文件上定位**：若界面直接渲染原始文件（如 Word 预览），解析正文与原始排版可能存在细微差异，建议用 `original` 字符串在渲染文本中检索定位，`start/end` 仅用于同一错误词多次出现时区分次序。

字符偏移为 Unicode 码点；JavaScript 的 `slice` 在含 emoji 的文本上会偏移 1 位，公文场景罕见。

---

## 6. 公文字段提取

### 接口

```txt
POST /api/documents/extractions
```

接收文件，解析正文并返回标准公文字段（14 项）。

### 请求示例

```json
{
    "filename": "公文.pdf",
    "content_base64": "文件内容的 Base64 编码",
    "include_parsed_content": false
}
```

### 请求字段

| 字段 | 必填 | 类型 | 默认值 | 说明 |
|------|------|------|--------|------|
| filename | 是 | string | — | 文件名（含扩展名） |
| content_base64 | 是 | string | — | 文件内容的 Base64 编码 |
| include_parsed_content | 否 | boolean | false | 是否返回解析后的正文内容 |

### 成功响应（HTTP 201）

```json
{
    "filename": "公文.pdf",
    "file_type": "pdf",
    "content_length": 1079,
    "fields": {
        "文件标题": "关于举办2026年北京教育系统依法治教专题培训班的通知",
        "来文单位": "北京市教育委员会",
        "来文字号": "",
        "收文编号": "行政上级[2026]1078号",
        "收文类别": "行政上级",
        "收文序号": "[2026]1078号",
        "原文日期": "2026年9月17日",
        "紧急程度": "",
        "阅文/办文": "",
        "时间节点": "2026年9月21日",
        "收文日期": "",
        "关联文件": "",
        "备注": "",
        "是否需明确建议牵头单位": ""
    },
    "parsed_content": null,
    "extraction_error": null
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| filename | string | 原始文件名 |
| file_type | string | 文件类型：pdf、docx、markdown 或 text |
| content_length | integer | 解析后正文长度 |
| fields | object | 14 项公文字段，键固定、顺序固定，值均为字符串，未识别到的为空字符串 |
| parsed_content | string/null | 解析后的正文；仅 `include_parsed_content=true` 时有值，否则为 null |
| extraction_error | string/null | 提取失败原因，成功为 null（见下文） |

### 字段说明

| 字段名 | 说明 | 示例 |
|--------|------|------|
| 文件标题 | 公文标题全文 | 关于印发《...》的通知 |
| 来文单位 | 发文机关/单位名称 | 教育部 |
| 来文字号 | 发文机关的发文字号（标题下方或版头处）；正文没有则为空 | 教社科司函〔2026〕9号 |
| 收文编号 | 本校收文登记章上的手写编号（PDF 首页顶部，视觉识别）；无收文章、或非 PDF 文件则为空。年份外的括号统一为半角方括号 `[ ]`，不含空格。**手写体识别可能有误**（常见：年份个别数字认错、括号被认丢），除括号形状外服务端不做校正，调用方需提供人工核对 | 行政上级[2026]1078号 |
| 收文类别 | 收文编号中年份括号之前的文字。由收文编号按字形拆分，不做校正；收文编号为空则为空；编号开头没有文字时为空 | 行政上级 |
| 收文序号 | 收文编号去掉类别后的剩余部分（年份括号 + 序号）。`收文类别` 与 `收文序号` 直接相连即为完整的 `收文编号` | [2026]1078号 |
| 原文日期 | 正文落款处的成文日期，格式固定为"YYYY年M月D日" | 2026年1月15日 |
| 紧急程度 | 原文明确标注的紧急程度（特急/急件/加急/平件），未标注则为空 | 加急 |
| 阅文/办文 | 需要阅览还是办理 | 阅文 |
| 时间节点 | **只返回一个日期**（格式同原文日期）。取值顺序：① 正文中要求本单位（北京航空航天大学，含"北航""各高校""各单位"等包含本单位的称呼）办理事项的时间，有多个时取最早到来的一个，时间段取起始日；② 没有针对本单位的，取针对其他单位的时间要求中最早的一个；③ 仍没有，取正文中最晚的日期（通常即落款日期）；④ 正文没有任何具体日期才为空。只认原文明确写到"日"的日期，"11月份""年底前"等不计 | 2026年9月21日 |
| 收文日期 | **暂不识别，固定返回空字符串**（字段保留以兼容现有调用方） | "" |
| 关联文件 | 相关依据文件 | 根据《...》第X条 |
| 备注 | 补充说明 | — |
| 是否需明确建议牵头单位 | 是否需要指定主办部门 | 是 |

未识别到的字段返回空字符串。

**收文编号拆分示例**（括号已统一为 `[ ]`；纯按字形拆分，识别有误时照样拆）：

| 收文编号 | 收文类别 | 收文序号 |
|----------|----------|----------|
| 信件[2026]100号 | 信件 | [2026]100号 |
| 行政上级12036]1078号（识别有误） | 行政上级 | 12036]1078号 |
| [2026]100号（缺类别） | （空） | [2026]100号 |
| （空） | （空） | （空） |

`extraction_error` 用于区分提取失败原因（成功时为 `null`）：

| extraction_error 值 | 含义 |
|--------------------|------|
| null | 提取成功 |
| 上游未响应: ... | LLM 服务超时/连接失败（网络层）；上游连续失败时服务会短暂暂停调用，此时为"上游未响应: 上游连续失败，暂停调用" |
| 上游拒绝: HTTP xxx | LLM 服务返回错误状态码 |
| 模型未返回内容（重试耗尽） | 模型未产出有效结果（已自动重试） |
| 上游响应过慢，已用尽 Ns 总时长预算 | 单次提取总耗时超过上限（默认 150 秒）后放弃 |
| 服务繁忙：排队等待超过 Ns，请稍后重试 | 同时进行的提取过多，排队超时（默认 60 秒） |
| 提取异常: ... | 其他内部异常 |

`extraction_error` 非 null 时 `fields` 可能为全空，调用方应提示"提取失败"而非"没有可提取字段"。

### 错误响应

| 状态码 | 说明 |
|--------|------|
| 400 | 不支持的文件类型 |
| 422 | 参数校验失败 / 无效 Base64 / 文档解析失败 / 文本编码无法识别（TXT、MD 需为 UTF-8 或 GB18030） |

---

## 7. 调用示例

### Python

```python
import base64
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE = "https://85af8f.xhang.buaa.edu.cn:52811"

# 文本审查（批量 key-value；问题列表在每条结果的 typo / nonstandard 子对象里）
resp = requests.post(f"{BASE}/api/documents/text-guard",
                     json={"id1": "会议记要已存档。"},
                     verify=False, timeout=180)
for id_, result in resp.json().items():
    for section in ("typo", "nonstandard"):
        for issue in (result.get(section) or {}).get("issues", []):
            print(id_, issue["original"], "→", issue["suggestion"],
                  f"({section}/{issue.get('confidence')})")

# 文件审查（含位置自校验）
with open("公文.docx", "rb") as f:
    b64 = base64.b64encode(f.read()).decode()
resp = requests.post(f"{BASE}/api/documents/file-guard",
                     json={"filename": "公文.docx", "content_base64": b64},
                     verify=False, timeout=300)
data = resp.json()
parsed = data.get("parsed_content") or ""
review = data.get("review") or {}
for section in ("typo", "nonstandard"):
    for issue in (review.get(section) or {}).get("issues", []):
        assert parsed[issue["start"]:issue["end"]] == issue["original"]

# 字段提取
resp = requests.post(f"{BASE}/api/documents/extractions",
                     json={"filename": "公文.pdf", "content_base64": b64},
                     verify=False, timeout=300)
fields = resp.json()["fields"]
```

### curl

```bash
# 文本审查（批量）
curl -sk -X POST https://85af8f.xhang.buaa.edu.cn:52811/api/documents/text-guard \
  -H "Content-Type: application/json" \
  -d '{"id1": "会议记要已存档。"}'

# 文件审查
curl -sk -X POST https://85af8f.xhang.buaa.edu.cn:52811/api/documents/file-guard \
  -H "Content-Type: application/json" \
  -d '{"filename": "公文.docx", "content_base64": "'"$(base64 -w0 公文.docx)"'"}'

# 字段提取
curl -sk -X POST https://85af8f.xhang.buaa.edu.cn:52811/api/documents/extractions \
  -H "Content-Type: application/json" \
  -d '{"filename": "公文.pdf", "content_base64": "'"$(base64 -w0 公文.pdf)"'"}'
```

---

## 8. 注意事项

1. **文件不留存**：上传文件解析完成后立即删除，如需留档请自行保存原件；
2. **超时设置**：

   | 接口 | 实测耗时 | 建议客户端超时 |
   |------|----------|----------------|
   | text-guard | 0.1~10 秒 | ≥60 秒 |
   | file-guard | 0.2~5 秒 | ≥60 秒 |
   | extractions（txt/docx） | 1~5 秒 | ≥120 秒 |
   | extractions（PDF） | 短公文约 6 秒；长 PDF 主要取决于解析耗时（25 页约 25 秒） | **≥300 秒，建议 360 秒** |

   PDF 字段提取耗时由三段组成：PDF 解析（与收文章视觉识别并行）+ 字段提取。2026-11-29 优化模型调用后，收文章视觉识别约 1 秒、字段提取约 1~2 秒（此前分别为 6~68 秒、42~79 秒）。上游模型偶有抖动，**建议客户端超时仍保持 ≥300 秒**，低于该值在上游异常时可能收不到结果（服务端仍会处理完成）；
3. **检查状态**：条目仅含 `{"error": ...}` 表示该次检查未完成；子对象 `analysis_mode: "rules_only"` 表示仅完成规则级检查（模型检测跳过），均应以"检查暂时不可用"提示用户，不要当作"没有问题"；
4. **字符保真**：解析正文忠实还原源文件内容（含中文引号、下划线、特殊符号），可直接用于高亮与比对；
5. **并发**：请避免瞬时大量并发请求，重负载场景建议做排队或限速。
