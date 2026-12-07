# Localization Planning 定位与翻译系统

面向仓库级代码翻译的公测规划、测试组装、跨语言测试映射与源码依赖定位工具，并提供基于批次迭代的端到端翻译与 Docker 沙箱验证流水线

## 文件结构

```text
localization_planning/
├─ README.md                        项目总览、部署指南与模块说明
├─ pyproject.toml                   Python 包配置与核心依赖声明
├─ default.example.yaml             主配置模板（数据集、CodeGraph 与嵌入模型）
├─ .env.example                     LLM 接口与采样参数环境变量模板
├─ codegraph_api/                   基于 Node.js 24 与 CodeGraph SDK 的 HTTP 索引服务
│  ├─ package.json                  Node 服务依赖与启动脚本
│  └─ src/                          服务入口、仓库索引与调用/依赖查询实现
├─ docker/                          多语言公测沙箱镜像与容器内测试脚本
│  ├─ Dockerfile                    集成 Python/Java/C#/C++/Rust 工具链的测试镜像
│  ├─ build_image.sh                构建 localization-test:latest 镜像脚本
│  └─ run_tests.sh                  容器内统一编译、收集与执行公测入口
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
   ├─ build_config.py               每批构建配置与测试入口生成
   ├─ target_dependencies.py        定位当前公测引用的已交付目标侧业务符号
   ├─ system_prompt.py              翻译与修复系统提示词及构建配置上下文构造
   ├─ batch_contracts.py            批次原文/测试切片裁剪与产出文件安全合同校验
   ├─ translate_batch.py            本批翻译/修正请求调度与校验后源码写入
   └─ target_verification.py        调用 Docker 镜像执行累计公测并核对结果报告
```

---

## 快速开始（从零部署）

### 1. 基础环境要求

- Python `>= 3.11`
- Node.js `24.x`（`codegraph_api` 依赖内置 `node:sqlite`，已在 `v24.15.0` 验证）
- Docker（用于构建与运行多语言沙箱测试容器 `localization-test:latest`）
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

### 5. 构建 Docker 沙箱测试镜像

首次部署或修改 `docker/Dockerfile`、`docker/run_tests.sh` 后，在项目根目录构建统一的五语言测试镜像（默认标签为 `localization-test:latest`）

```bash
bash docker/build_image.sh
```

### 6. 准备数据集目录

数据集需按 `<数据集根目录>/<翻译对>/<仓库名>/` 组织，内部包含 `source_project/` 与 `target_project/`，目标工程的公测文件放置在 `public_test/` 或 `public_tests/` 目录下（可位于子目录）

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

# 检查 Docker 测试镜像是否存在
docker images localization-test:latest
```

若 `codegraph_api` 未运行，使用服务器上的 Node 24 运行时拉起

```bash
cd /home/srp/SRP/localization_planning/codegraph_api
PATH=/home/srp/SRP/RepairAgent_26_11_2/runtime/node-v24.15.0-linux-x64/bin:$PATH nohup npm start > codegraph.log 2>&1 &
```

### 2. 切换任务前的必改配置

每次运行前，先核对根目录下的两份配置：

1. **编辑 `default.yaml`**
   - 更新 `dataset.source_lang`、`dataset.target_lang` 与 `dataset.repository` 为目标仓库
   - 确认 `dataset.path` 为 `/home/srp/SRP/localization_planning/dataset`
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
- `logs/<翻译对>/<仓库>/plan.json`：全仓测试分批结果
- `logs/<翻译对>/<仓库>/assembly/round_NNN/target_project/`：每批组装出的累计公测文件
- `logs/<翻译对>/<仓库>/batch_NNN/`：每批的 `assembly.json`（组装清单）、`mapping.json`（映射结果）、`source_ranges.json`（源码范围）、翻译请求/回复、测试报告与运行摘要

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
