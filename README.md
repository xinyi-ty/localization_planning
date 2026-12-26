# Localization Planning 定位与翻译系统

面向仓库级代码翻译的公测规划、测试组装、跨语言测试映射与源码依赖定位工具，并提供基于批次迭代的端到端翻译与 Docker 沙箱验证流水线

## 文件结构

```text
localization_planning/
├─ README.md                        项目总览、部署指南与模块说明
├─ pyproject.toml                   Python 包配置与核心依赖声明
├─ default.example.yaml             主配置模板（数据集、CodeGraph 与嵌入模型）
├─ .env.example                     LLM 接口与采样参数环境变量模板
├─ harbor/                          Harbor 数据集构建器与五语言离线基础镜像
│  ├─ build_translation_harbor.py   生成标准 Harbor 数据集任务脚本
│  └─ docker_base/build_all.sh      构建 repo-trans-base-{python,java,csharp,cpp,rust}:latest 离线镜像
├─ docker/                          容器内逐批公测运行入口
│  └─ run_tests.sh                  在离线基础镜像内统一编译、收集与执行累计公测
├─ localization/                    核心定位与规划包
│  ├─ __init__.py                   导出对外门面类 Localization
│  ├─ api.py                        统一对外接口（分批、组装、映射、源码获取）与共享分析缓存
│  ├─ config.py                     配置加载、语言别名路由、翻译对与路径安全校验
│  ├─ codegraph.py                  CodeGraph HTTP 客户端、符号 key 转换与请求级缓存
│  ├─ file_context.py               源码读取、编码探测、词法切分与文件快照校验
│  ├─ llm.py                        通用 LLM HTTP 调用、重试与完整 JSON 回复解析
│  ├─ prompts.py                    分批、组装与映射核验提示词及消息构造
│  ├─ public_test_analysis.py       公测用例识别、代码范围提取与调用关系分析
│  ├─ public_test_plan.py           公测分批规划、用例覆盖及跨批依赖合法性校验
│  ├─ assembly_constraints.py       公测组装前置约束计算、固定锚点与安全声明扩展
│  ├─ assembly_render.py            按选定行区间原位渲染测试源码并处理跨语言导入绑定
│  ├─ assembly.py                   组装同构复核、模型反馈修正与沙箱目录物化
│  ├─ mapping_retrieval.py          Jina 嵌入加载、符号词提取与相似度混合召回
│  ├─ mapping_sources.py            源语言测试发现与沿调用链追踪源业务候选
│  ├─ mapping_review.py             LLM 两阶段候选核验、逐候选复核与确定性保底策略
│  ├─ mapping.py                    测试映射编排入口及兼容重导出
│  ├─ source_extract.py             源函数匹配、跨文件片段定位与源码范围输出
│  ├─ source_dependencies.py        基于原文补充导入、头文件与类初始化依赖
│  └─ tests/                        定位、规划、组装、映射与合同单元测试集
└─ translation/                     批次翻译与验证执行包
   ├─ main.py                       仓库工作区初始化、按批编排与运行摘要生成
   ├─ target_project.py             候选工程准备、通过批次发布与已交付状态记录
   ├─ build_config.py               从 Harbor 任务继承构建配置并生成 Rust 分批入口
   ├─ target_dependencies.py        定位当前公测引用的已交付目标侧业务符号
   ├─ system_prompt.py              翻译与修复系统提示词及构建配置上下文构造
   ├─ batch_contracts.py            批次原文/测试切片裁剪与产出文件安全合同校验
   ├─ file_tools.py                 增量翻译文件工具（create_file 与 edit_file 局部替换）
   ├─ translate_batch.py            本批翻译/修正请求调度与校验后源码写入
   ├─ target_verification.py        在离线基础镜像（--network none）执行累计公测并核对报告
   └─ harbor_verifier.py            全批次结束后调用 Harbor tests/test.sh 执行私有测试验收
```

---

## 快速开始（从零部署）

### 1. 基础环境要求

- Python `>= 3.11`
- Node.js `24.x`（`codegraph_api` 依赖内置 `node:sqlite`，已在 `v24.15.0` 验证）
- Docker（用于构建与运行五语言离线基础镜像 `repo-trans-base-{python,java,csharp,cpp,rust}:latest`）
- CUDA GPU（可选，用于本地加速 Jina 嵌入推理或本地部署 vLLM 模型）

### 2. 安装 Python 依赖

在项目根目录创建虚拟环境并安装项目包

```bash
python3 -m venv .venv
source .venv/bin/activate

# 若使用 Blackwell 架构 GPU，先安装 CUDA 12.8 对应 PyTorch
python -m pip install "torch==2.7.1+cu128" --extra-index-url https://download.pytorch.org/whl/cu128

# 安装本仓库与核心依赖
python -m pip install -e .
```

### 3. 启动 CodeGraph HTTP 服务

`codegraph_api` 为独立常驻进程，通过 POST + JSON 提供代码索引、调用链与依赖查询，服务所在机器必须能够直接访问 `default.yaml` 中指定的数据集与工作区路径

```bash
cd codegraph_api
node --version   # 确认输出为 v24.x.x
npm ci
npm start        # 默认监听 http://127.0.0.1:3000，可通过 HOST/PORT 环境变量覆盖
```

### 4. 准备本地 Jina 代码嵌入模型

测试映射模块默认使用 `jinaai/jina-code-embeddings-1.5b`（推荐锁定版本 `39aeb4fb9b60f930934c78ae5d749a46287c248a`），将模型权重下载到本地目录后，在 `default.yaml` 的 `mapping.model_path` 中填写该目录的绝对路径

`JinaEmbeddings` 默认按 `torch.cuda.is_available()` 自动选择设备（有 CUDA 时使用 `cuda` + `float16`，无 CUDA 时使用 `cpu` + `float32`）若机器没有 GPU 或显存不足，可在启动命令前加上 `CUDA_VISIBLE_DEVICES=""`，强制映射阶段改用 CPU 运行

### 5. 构建五语言离线基础镜像

首次部署时，构建 Harbor 评测与逐批沙箱共用的五语言离线基础镜像（运行时强制 `--network none`）

```bash
bash harbor/docker_base/build_all.sh
```

### 6. 准备 Harbor 数据集目录

数据集按标准 Harbor 结构 `<数据集根目录>/<翻译对>/<仓库名>/` 组织，包含 `task.toml`、`environment/source_project/`、`environment/target_project/`（自带真实构建配置与公测，部分 Rust 任务含初始 `src/*.rs` 脚手架）以及与工作区物理隔离的 `tests/test.sh`（私有测试仅在全部批次结束后执行）

当前支持的 7 个翻译对为：`C#_to_Java`、`C++_to_Python`、`Java_to_C#`、`Java_to_Python`、`Python_to_C++`、`Python_to_Java`、`Python_to_Rust`

### 7. 初始化与填写配置文件

在项目根目录从模板复制配置文件，切勿将真实密钥提交到版本库

```bash
cp -n default.example.yaml default.yaml
cp -n .env.example .env
```

修改 `default.yaml` 中的核心字段

```yaml
dataset:
  path: /abs/path/to/dataset
  source_lang: Java
  target_lang: Python
  repository: sample_repo
output_dir: results
codegraph:
  base_url: http://127.0.0.1:3000
  timeout_seconds: 120
mapping:
  model_path: /abs/path/to/jina-code-embeddings-1.5b
  model_id: jinaai/jina-code-embeddings-1.5b
  model_revision: 39aeb4fb9b60f930934c78ae5d749a46287c248a
  query_prompt: "Find an equivalent code snippet given the following code snippet:\n"
  document_prompt: "Candidate code snippet:\n"
  max_length: 4096
```

修改 `.env` 中的模型接口与调用参数（`LLM_ENDPOINT` 需填写完整的 Chat Completions 接口 URL）

```dotenv
LLM_ENDPOINT=https://your-provider.example/v1/chat/completions
LLM_MODEL=your-model-name
LLM_API_KEY=your-api-key
LLM_TIMEOUT_SECONDS=120
LLM_MAX_OUTPUT_TOKENS=16384
LLM_TEMPERATURE=0
# 仅在服务支持 thinking 参数时启用
# LLM_THINKING=disabled
```

### 8. 运行验证与主流程

```bash
# 运行定位与规划单元测试（需确保 Node 24 在 PATH 中）
PYTHONPATH=. .venv/bin/python -m pytest localization/tests -q

# 运行单仓库端到端翻译与公测验证流程
.venv/bin/python -m translation.main
```

---

## 服务器上开始

在已部署完成的服务器上（以 `/home/srp/SRP/localization_planning` 为例）开始新任务时，建议按以下顺序检查配置与启动服务

### 1. 检查前置常驻服务

确认 CodeGraph 服务、LLM 推理服务与 Docker 镜像均处于可用状态

```bash
# 检查 CodeGraph（3000 端口）与 vLLM 服务进程
pgrep -af 'src/server.js|vllm serve'

# 检查五语言离线基础镜像是否存在
docker images 'repo-trans-base-*'
```

若 `codegraph_api` 未运行，使用最新上游目录 `/home/srp/SRP/codegraph_api` 与 Node 24 运行时拉起

```bash
cd /home/srp/SRP/codegraph_api
PATH=/home/srp/SRP/RepairAgent_26_11_2/runtime/node-v24.15.0-linux-x64/bin:$PATH nohup npm start > codegraph.log 2>&1 &
```

### 2. 切换任务前的必改配置

每次运行前，先核对根目录下的两份配置：

1. **编辑 `default.yaml`**
   - 更新 `dataset.source_lang`、`dataset.target_lang`，设置 `dataset.all_projects`（`true` 跑当前翻译对全部仓库，`false` 只跑 `dataset.projects` 列表）
   - 确认 `dataset.path` 为 `/home/srp/SRP/localization_planning/harbor_dataset`
   - 确认 `mapping.model_path` 指向 `/home/srp/SRP/RepairAgent_26_11_2/Models/jina-code-embeddings-1.5b`
   - 确认 `codegraph.base_url` 与正在监听的服务端口一致（默认为 `http://127.0.0.1:3000`）
2. **编辑 `.env`**
   - 核对 `LLM_ENDPOINT`（如本地 vLLM 地址或外部 API）、`LLM_MODEL` 与 `LLM_API_KEY`
   - 根据模型能力调整 `LLM_TIMEOUT_SECONDS`、`LLM_MAX_OUTPUT_TOKENS`、`LLM_TEMPERATURE` 及可选的 `LLM_THINKING`
3. **检查工作目录冲突**
   - 主流程要求 `results/<LLM_MODEL>/workspace/<翻译对>/<仓库>/` 尚未存在；若需重跑同一模型与同一仓库，先清理或备份旧目录

### 3. 启动命令与产出目录

注意显卡显存分配：若本机同时运行了本地 vLLM（例如占用约 90% 显存），剩余显存通常不足以再加载 `jina-code-embeddings-1.5b`（会导致 CUDA OOM）此时应在启动命令前添加 `CUDA_VISIBLE_DEVICES=""` 屏蔽 GPU，使映射模块自动回退到 CPU（`float32`）运行

```bash
cd /home/srp/SRP/localization_planning

# 显存充足时（Jina 使用 GPU）
.venv/bin/python -m translation.main

# 显卡显存不足或被 vLLM 占满时（强制映射模块使用 CPU，推荐）
CUDA_VISIBLE_DEVICES="" .venv/bin/python -m translation.main

# 通过命令行覆盖配置文件或语言对，支持脚本按翻译对串行批量执行
CUDA_VISIBLE_DEVICES="" .venv/bin/python -m translation.main --config default.yaml --source_lang Python --target_lang Rust

# 单独对已完成翻译的目标工程执行 Harbor 私测验收
.venv/bin/python -m translation.harbor_verifier --dataset harbor_dataset --pair <翻译对> --repo <仓库名> --target <译文目录> --output <日志目录>
```

若需在服务器上跑全量单元测试，需临时将 Node 24 加入 `PATH`

```bash
cd /home/srp/SRP/localization_planning
PATH=/home/srp/SRP/RepairAgent_26_11_2/runtime/node-v24.15.0-linux-x64/bin:$PATH \
  PYTHONPATH=. .venv/bin/python -m pytest localization/tests -q
```

运行产物统一写入 `results/<LLM_MODEL>/`

- `workspace/<翻译对>/<仓库>/source_project/`：源工程工作副本
- `workspace/<翻译对>/<仓库>/input/target_project/`：原始目标公测副本
- `workspace/<翻译对>/<仓库>/target_project/`：累计公测全部通过的当前正式目标工程
- `logs/<翻译对>/run_summary.json`：串行多仓库运行汇总（成功、失败、跳过清单与各仓 `reward`）
- `logs/<翻译对>/<仓库>/plan.json`：全仓测试分批结果
- `logs/<翻译对>/<仓库>/assembly/round_NNN/target_project/`：每批组装出的累计公测文件
- `logs/<翻译对>/<仓库>/batch_NNN/`：每批的 `assembly.json`（组装清单）、`mapping.json`（映射结果）、`source_ranges.json`（源码范围）、翻译请求/回复、测试报告与运行摘要
- `logs/<翻译对>/<仓库>/harbor_verifier/`：全批次结束后的 Harbor 私测验收日志与产物（`verifier/reward.txt`、`reward.json`、`report.json`、`effective_fix.patch`、`public_test_output.log`、`private_test_output.log`）

---

## 4 个功能模块介绍

定位层通过 `localization.Localization` 对外暴露 4 个核心能力，所有模块共享 `public_test_analysis.py` 提供的用例清单与文件快照，并统一通过 `codegraph.py` 与上游索引交互

### 1. 测试分批（`plan_tests`）

- **核心职责**：将目标工程的全量公测拆分为由浅入深的增量批次，指导翻译按批推进、逐步验收
- **主要实现**：`localization/public_test_analysis.py`、`localization/public_test_plan.py`、`localization/prompts.py`
- **工作方式**：先提取全量公测用例清单、完整源码与公测内部调用关系，由 LLM 一次性生成分批计划；程序随后校验用例是否 100% 覆盖且无重复，并阻断“前批用例依赖后批用例”的非法顺序，引导生成粒度适中的批次

### 2. 公测组装（`assemble_tests` / `iter_assembled_tests`）

- **核心职责**：为每一批生成一个自洽、可独立编译运行的累计目标公测目录（包含第 1 批至当前批的全部用例与必需辅助代码）
- **主要实现**：`localization/assembly_constraints.py`、`localization/assembly_render.py`、`localization/assembly.py`
- **工作方式**：
  - `assembly_constraints.py` 预先计算本轮固定锚点、安全声明边界与不可提前引入的后续用例范围
  - `assembly_render.py` 按选定行号区间原位渲染源码，并按语言规则补回或裁剪跨文件导入绑定
  - `assembly.py` 执行同构与语法/引用校验，未通过时允许携带诊断反馈交由模型修正一轮，最终物化到隔离输出目录

### 3. 测试映射（`map_tests`）

- **核心职责**：为本批新增的每个目标公测用例，从源工程中定位对应的源语言测试用例及其直接测试的源业务函数
- **主要实现**：`localization/mapping_retrieval.py`、`localization/mapping_sources.py`、`localization/mapping_review.py`、`localization/mapping.py`
- **工作方式**：
  - `mapping_sources.py` 识别源工程测试文件，并沿静态调用链追踪每个源测试覆盖的业务函数、构造函数与类型成员
  - `mapping_retrieval.py` 结合 `JinaEmbeddings` 向量相似度与符号 Token 重合度加分召回候选
  - `mapping_review.py` 通过 LLM 两阶段核验（初筛 + 逐候选复核）确认最终映射，并在无匹配时启用基于直接调用证据的确定性保底策略

### 4. 源码获取（`extract_source`）

- **核心职责**：根据映射得到的源业务函数入口，提取完整的实现源码范围及项目内外依赖，作为本批翻译的准确原文上下文
- **主要实现**：`localization/source_extract.py`、`localization/source_dependencies.py`
- **工作方式**：按 `(name, filePath, startLine)` 三元 key 匹配入口并归并所属类，借助 CodeGraph 与文件原文分析追踪成员调用、基类/接口、头文件、跨文件片段（如 C# `partial` 与 C++ 类外实现）及导入上下文，经文件快照校验后去重输出 `entry_units` 与 `dependencies`

### 独立调用示例

```python
from localization import Localization
from localization.config import load_config

locator = Localization(load_config())

# 1. 分批
batches = locator.plan_tests("Java_to_Python", "sample")

# 2. 组装
rounds = locator.assemble_tests(
    batches,
    ["/path/to/dataset/Java_to_Python/sample/target_project/public_test"],
    output_dir="/tmp/assembled_sample",
)

# 3. 映射
mapping_result = locator.map_tests("Java_to_Python", "sample", batches[0])

# 4. 源码获取
source_bundle = locator.extract_source(
    "sample",
    [{"filePath": "src/Service.java", "name": "run", "startLine": 10}],
)
```

---

## 系统工作流程

系统采用**“一次全仓分批、逐批增量交付、累计公测验收”**的闭环流水线，核心入口位于 `translation/main.py` 的 `run_repository`

### 端到端主流程

```text
校验 task.toml 与隔离工作区（仅复制 environment/source_project 与 environment/target_project，绝不接触 tests/）
  │
  ▼
[1] 测试分批（plan_tests）────────► 校验全用例覆盖、无重复、无跨批前向依赖（失败最多反馈修正 2 次）
  │                                  输出：logs/<翻译对>/<仓库>/plan.json
  ▼
按批号顺序循环（batch = 1 .. N）：
  ├─► [2] 累计公测组装 ────────────► 固定第 1..batch 批锚点，屏蔽后续批用例；语法/引用/同构核验（最多修正 2 次）
  │                                  输出：assembly/round_NNN/ 与 batch_NNN/assembly.json
  ├─► [3] 跨语言测试映射 ──────────► 源测试发现 + Jina/符号混合召回 + LLM 两阶段核验（初筛 + 逐候选复核）+ 兜底
  │     │                            输出：batch_NNN/mapping.json
  │     ├─ 无确认源函数 & 尚无已发布译文 & 非末批 ──► 推迟本批，待映射用例并入下一批（defer_until_first_mapping）
  │     └─ 无确认源函数 & 已有已发布译文 ────────────► 复用前批译文直接进入累计公测验证（reuse_previous）
  ├─► [4] 源码与依赖获取 ──────────► 三元 key 匹配 + CodeGraph 调用链与原文导入追踪 + 快照校验
  │                                  输出：batch_NNN/source_ranges.json
  ├─► [5] 批次翻译与合同校验 ──────► 继承真实构建配置、初始脚手架与目标依赖上下文 -> LLM 增量输出 create_files/edits -> 路径/布局/语法安全校验（最多修正 2 次）
  │                                  输出：batch_NNN/translation_request.json 与 translation_response.json
  ├─► [6] 离线编译探测与修复 ──────► 在对应语言 repo-trans-base-* 镜像（--network none）中 probe；有错则触发 translate_repair（最多 2 轮）
  ├─► [7] 离线累计公测验收 ────────► 运行第 1..batch 批全部公测用例；若复用前批失败且无诊断可修则回退推迟，否则带诊断修正（最多 2 轮）
  └─► [8] 发布正式目标工程 ────────► 仅在累计公测全部通过后，覆盖发布到 workspace/.../target_project/，记录已实现源符号
  │
  ▼
[9] Harbor 私测验收 ─────────────► 全批次结束后在离线容器执行 tests/test.sh（防作弊还原 + 私测），结果不回喂 LLM
```

### 各阶段逻辑、核验机制与失败重试

#### 1. 通用 LLM 请求与重试基座（`localization/llm.py`）

- **传输层重试**：对瞬时 HTTP 状态码及网络异常自动退避重试，上限为 `TRANSPORT_MAX_RETRIES = 2` 次
- **校验反馈循环（`request_with_feedback`）**：每次模型返回后立即执行业务校验；若抛出可修正的 `FeedbackError` 且模型回复未截断（`finish_reason` 为正常结束），则把具体错误原因拼入下一轮对话要求修正，默认最多修正 `2` 次；遇到不可恢复的 `ValueError` 或截断回复时直接中止报错

#### 2. 测试分批（`public_test_plan.py`）

- **输入与生成**：提取全量公测用例清单、公测源文件原文及静态调用关系，由 LLM 一次生成由浅入深的多批测试计划
- **核验机制**：
  - 验证回复 JSON 格式合法、批号连续有效
  - 校验全仓所有目标公测用例 **100% 覆盖、不遗漏、不重复**
  - 校验依赖方向合法：禁止“前批用例调用或依赖后批用例”，发现跨批前向依赖时定位具体调用关系并打回
- **失败重试**：未通过核验时通过 `request_with_feedback`（`max_retries=2`）将缺失/重复/违规依赖诊断返回给模型重排，仍失败则抛出异常中止流程

#### 3. 累计公测组装（`assembly_constraints.py`、`assembly_render.py`、`assembly.py`）

- **输入与生成**：对第 `k` 批，综合第 `1..k` 批新增及历史累计用例，先由程序计算固定锚点（必须保留的行区间）与安全声明边界，屏蔽第 `k+1..N` 批后续用例；再由 LLM 选择必需的辅助函数、夹具和导入范围，程序按原文顺序合并渲染并补回或裁剪跨语言导入绑定
- **核验机制**：
  - 检查文件覆盖完整、所选行号区间不越界、不包含被屏蔽的后续批次用例代码
  - 对生成的测试目录执行语言级语法与符号引用校验（如 Python AST / 符号表检查，Java/C#/C++/Rust 文件与声明结构核验）
- **失败重试**：校验失败时通过 `request_with_feedback`（`max_retries=2`）携带具体报错信息重建提示词交由模型修正；全部批次完成后保留 `logs/.../assembly/round_NNN/` 供追溯

#### 4. 跨语言测试映射（`mapping_sources.py`、`mapping_retrieval.py`、`mapping_review.py`、`mapping.py`）

- **召回策略**：
  - 先识别源工程测试文件并沿静态调用链追踪每个源测试直接调用的业务函数与构造函数
  - 使用 `JinaEmbeddings` 向量相似度结合标识符 Token 重合度加分，对源测试和业务函数进行混合召回（若源测试无调用边或未识别到源测试，自动切换为业务函数直召回）
- **两阶段核验与兜底**：
  - **初筛核验**：LLM 从候选列表中筛选相关源测试/源函数编号（校验编号合法性，格式错误最多反馈修正 2 次）
  - **逐候选复核**：当首次初筛返回空集时，自动触发逐候选二阶段复核（最多 2 次格式修正），减少漏召回
  - **确定性保底**：若两阶段仍未确认，优先按与目标公测同名的直接调用证据保底，其次在满足最低分数阈值（`0.5`）时按最高综合分兜底采用 Top-1
- **批次容错流转（`translation/main.py`）**：
  - 若首批或尚无已发布译文时映射为空，自动把该批用例标记为 `deferred` 并顺延并入下一批一并重新映射；仅当**末批**仍无映射且尚无任何已发布译文时显式报错
  - 若已有前批通过译文且本批映射为空，则跳过翻译，直接复用前批译文运行累计公测（`reuse_previous`）

#### 5. 源码与依赖获取（`source_extract.py`、`source_dependencies.py`）

- **提取逻辑**：按 `(name, filePath, startLine)` 三元 key 精确定位源函数及所属类，通过 CodeGraph 与文件原文补充成员调用、基类/接口、头文件、跨文件片段（如 C# `partial`、C++ 类外实现）及导入声明
- **核验机制**：通过 `check_snapshot` 对提取的文件与行号范围执行快照一致性核验，确保范围有效且无合并片段歧义；若 `entry_units` 为空则显式报错，避免无源码上下文盲目翻译

#### 6. 批次翻译、Docker 验证与诊断修复（`batch_contracts.py`、`translate_batch.py`、`target_verification.py`、`translation/main.py`）

- **安全与格式合同校验（`validated_files`）**：
  - 模型回复必须为合法 JSON 且包含 `files` 与 `implemented` 声明
  - 严格限制产出文件路径落在目标语言允许的源码布局内（`SOURCE_LAYOUTS`），禁止越界写路径、禁止覆盖本批公测文件或写入构建配置/测试目录
  - 对产出源码执行基础语法与文本字节校验，不通过时触发 `request_with_feedback`（`max_retries=2`）要求模型重写
- **编译探测与累计公测修复循环（`MAX_REPAIR_ROUNDS = 2`）**：
  - 翻译写入候选工程后，先在任务 `task.toml` 指定的离线基础镜像（`--network none`）中执行 `probe_compilation`（仅编译或 pytest 收集）；若产生编译/收集诊断且未达修复上限，立即把诊断信息传给 `translate_repair` 进行针对性修正
  - 探测通过后执行 `run_target_tests` 运行第 `1..k` 批全部累计公测；若测试失败且提取到可修复诊断（或复用前批在末批带诊断失败），同样触发 `translate_repair`（累计最多 `2` 轮修复）
  - 中间批若走 `reuse_previous` 复用前批译文运行累计公测失败且无诊断可修，不会直接判全仓失败，而是降级为 `defer_reuse_failure`，将该批用例顺延到下一批一并重新映射和翻译
- **原子发布策略**：只有当本批**累计公测全部通过**后，`publish_project` 才会把候选工程覆盖发布到正式 `target_project/`；若某批最终失败，已通过的前序正式工程完整保留，失败现场与报告全部留存在 `batch_NNN/` 中
