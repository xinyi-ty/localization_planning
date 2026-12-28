# Incremental Repository-Level Code Translation

An incremental, test-driven planning, localization, translation, and offline verification pipeline for repository-level cross-language code translation. Given a Harbor-formatted benchmark task containing a source repository and target public tests, the system partitions public tests into dependency-respecting batches, assembles cumulative self-contained test suites per round, maps target tests to source-language entries, extracts minimal source context, translates incrementally via `create_files` and `edits`, verifies each batch inside an offline Docker container (`--network none`), and evaluates the final artifact against held-out private tests.

Supported translation pairs (7):
`C#_to_Java`, `C++_to_Python`, `Java_to_C#`, `Java_to_Python`, `Python_to_C++`, `Python_to_Java`, `Python_to_Rust`

## Repository Structure

```text
.
├─ README.md                        Project overview, setup, and usage guide
├─ pyproject.toml                   Python package metadata and core dependencies
├─ default.example.yaml             Main runtime configuration template
├─ .env.example                     LLM endpoint and sampling parameter template
├─ codegraph_api/                   Node.js HTTP service for symbol indexing and dependency graphs
├─ docker/                          Offline base images and per-batch test runner
│  ├─ run_tests.sh                  Compiles and executes cumulative public tests offline
│  └─ base/
│     ├─ build_all.sh               Builds repo-trans-base-{python,cpp,java,csharp,rust}:latest
│     └─ {python,cpp,java,csharp,rust}/Dockerfile
├─ localization/                    Public-test planning, assembly, mapping, and slicing
│  ├─ __init__.py                   Exports the Localization facade
│  ├─ api.py                        Unified facade (plan_tests, assemble_tests, map_tests, extract_source)
│  ├─ config.py                     Config loading, language/pair validation, and Harbor task checks
│  ├─ codegraph.py                  Thin HTTP client for codegraph_api with request-scoped caching
│  ├─ file_context.py               Encoding-aware file loading, lexical masking, and snapshots
│  ├─ llm.py                        OpenAI-compatible Chat Completions client and feedback retry loop
│  ├─ prompts.py                    Prompts for batch planning, assembly, and mapping review
│  ├─ public_test_analysis.py       Test discovery, declaration scopes, and call-graph collection
│  ├─ public_test_plan.py           LLM batch planning with dependency and coverage verification
│  ├─ assembly_constraints.py       Fixed anchors, future-test masking, and declaration expansion
│  ├─ assembly_render.py            Line-range source rendering and import restoration/pruning
│  ├─ assembly.py                   Isomorphism verification, feedback repair, and materialization
│  ├─ mapping_retrieval.py          Code embedding encoder and symbol-boosted hybrid retrieval
│  ├─ mapping_sources.py            Source-test discovery and business-entry traversal
│  ├─ mapping_review.py             Two-stage LLM candidate review and per-candidate reconfirmation
│  ├─ mapping.py                    Test mapping orchestration
│  ├─ source_extract.py             Entry resolution, cross-file fragments, and range extraction
│  ├─ source_dependencies.py        Import and Python module-level dependency tracing
│  └─ tests/                        Unit and contract test suite
└─ translation/                     Batch translation, verification, and publishing
   ├─ __init__.py                   Package initializer
   ├─ main.py                       Workspace isolation, batch loop, and summary reporting
   ├─ target_project.py             Candidate staging, scaffold seeding, and atomic publishing
   ├─ build_config.py               Inherits target build files and generates Rust batch entry
   ├─ target_dependencies.py        Resolves delivered target symbols referenced by new tests
   ├─ system_prompt.py              Translation, incremental update, and repair prompts
   ├─ batch_contracts.py            Source/test context slicing and output contract validation
   ├─ file_tools.py                 Sandboxed create_file and search/replace edit_file tools
   ├─ translate_batch.py            Batch translation/repair dispatch and file writes
   ├─ target_verification.py        Offline compilation probe, test execution, and report checks
   ├─ diagnostics.py                Compiler/test failure extraction with line±2 source context
   └─ harbor_verifier.py            Final offline Harbor private-test verification
```

Note: Datasets (`harbor_dataset/`), local configurations (`default.yaml`, `.env`), and experiment outputs (`results/`) are excluded from version control and distributed separately.

## System Architecture & Pipeline

The end-to-end entry point `translation/main.py` (`run_repository`) executes a closed-loop incremental pipeline:

```text
Validate task.toml & stage isolated workspace (copy environment/source_project and environment/target_project only)
  │
  ▼
[1] Batch planning (plan_tests)
      Partition all public tests into dependency-respecting batches; verify 100% coverage & no forward deps (max_retries=2)
      Output: logs/<PAIR>/<REPO>/plan.json
  │
  ▼
For batch = 1 .. N:
  ├─ [2] Cumulative public-test assembly (iter_assembled_tests)
  │        Pin anchors for batches 1..k, mask batches k+1..N, verify syntax/isomorphism (max_retries=2)
  │        Output: assembly/round_NNN/ and batch_NNN/assembly.json
  ├─ [3] Cross-language test mapping (map_tests)
  │        Source-test traversal + embedding/symbol hybrid retrieval + two-stage LLM review
  │        Output: batch_NNN/mapping.json
  │        - Empty & no prior published translation & non-final batch -> defer_until_first_mapping
  │        - Empty & prior published translation exists             -> reuse_previous
  ├─ [4] Source and dependency extraction (extract_source)
  │        Exact (filePath, name, startLine) lookup + transitive dependency ranges + snapshot check
  │        Output: batch_NNN/source_ranges.json
  ├─ [5] Incremental translation (translate_batch)
  │        JSON protocol {create_files, edits, implemented}; layout/path/syntax validation (max_retries=2)
  │        Output: batch_NNN/translation_request.json, translation_response.json
  ├─ [6] Offline compilation probe (probe_compilation)
  │        Run build/collect inside repo-trans-base-* (--network none); repair on diagnostics (MAX_REPAIR_ROUNDS=2)
  ├─ [7] Offline cumulative public tests (run_target_tests)
  │        Execute tests for batches 1..k; repair with line±2 context diagnostics (MAX_REPAIR_ROUNDS=2)
  │        or defer intermediate reuse failures (defer_reuse_failure)
  └─ [8] Atomic publishing (publish_project)
           Publish candidate to workspace/<PAIR>/<REPO>/target_project/ only after all cumulative tests pass
  │
  ▼
[9] Final private-test verification (run_harbor_verifier)
      Execute Harbor tests/test.sh offline (anti-cheat restore + hidden private tests); never fed back to the LLM
      Output: logs/<PAIR>/<REPO>/harbor_verifier/verifier/{reward.txt,reward.json,report.json}
```

### Core Localization API (`localization.Localization`)

- `plan_tests`: Uses full test source, extracted case metadata, and call-graph dependencies to produce contiguous incremental batches, validating complete non-overlapping coverage and topological ordering.
- `assemble_tests` / `iter_assembled_tests`: Builds self-contained cumulative public-test directories per round by combining deterministic anchors (`assembly_constraints.py`), in-place line-range rendering and import handling (`assembly_render.py`), and feedback-driven verification (`assembly.py`).
- `map_tests`: Matches target public tests to source-language tests via `JinaEmbeddings` and normalized symbol bonuses, traverses source call chains to candidate business symbols, and confirms matches through a two-stage LLM review (initial shortlist screening followed by per-candidate reconfirmation). Falls back to direct business-function retrieval when source tests yield no valid business candidates.
- `extract_source`: Resolves confirmed `(filePath, name, startLine)` keys to exact implementation ranges, cross-file fragments, and project/external dependencies under strict file snapshot checks.

### Translation & Verification Highlights

- **Incremental edit protocol**: Batch replies must be valid JSON containing exactly `create_files`, `edits` (exact or trailing-whitespace-tolerant search/replace slices), and `implemented`. Invalid keys, duplicate JSON keys, forbidden paths (build/test directories), or unknown/duplicate `implemented` entries raise `ReplyFormatError` and trigger unified feedback retry (`max_retries = 2`).
- **Offline verification & diagnostics**: Both `probe_compilation` and `run_target_tests` execute inside `--network none` containers built from `docker/base/`. Extracted compiler/runtime diagnostics attach `line±2` source snippets (`translation/diagnostics.py`, up to `MAX_CONTEXT_SNIPPETS = 10`; Rust relies on built-in compiler spans and attaches context only for runtime panics).
- **Strict error propagation**: Upstream `codegraph_api` responses are consumed directly without client-side masking or silent fallbacks.

## Requirements

- Python `>= 3.11`
- Node.js `24.x` (required by `codegraph_api` for built-in `node:sqlite`)
- Docker (for building and running offline language base images)
- CUDA GPU (optional; accelerates local embedding inference or self-hosted LLM serving)

## Setup & Installation

### 1. Install Python dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate

# Optional: install CUDA-enabled PyTorch matching your GPU architecture before editable install
python -m pip install "torch==2.7.1+cu128" --extra-index-url https://download.pytorch.org/whl/cu128

# Install pipeline dependencies and pytest (omit ".[dev]" if tests are not needed)
python -m pip install -e ".[dev]"
```

### 2. Start the `codegraph_api` HTTP service

`codegraph_api` runs as an external HTTP service providing symbol indexing, call graphs, and import/dependency queries. It must have direct filesystem access to the dataset and workspace paths configured in `default.yaml`.

```bash
cd codegraph_api
node --version   # Expect v24.x.x
npm ci
npm start        # Listens on http://127.0.0.1:3000 by default (configurable via HOST/PORT)
```

### 3. Prepare the code embedding model

Test mapping uses `jinaai/jina-code-embeddings-1.5b` (recommended revision: `39aeb4fb9b60f930934c78ae5d749a46287c248a`). Download the weights to a local directory and set `mapping.model_path` in `default.yaml`.

`JinaEmbeddings` automatically selects `cuda` (`float16`) when available or falls back to `cpu` (`float32`). When sharing a GPU with a local LLM server (e.g., vLLM), prefix commands with `CUDA_VISIBLE_DEVICES=""` to run embeddings on CPU.

### 4. Place the Harbor dataset

Unpack the separately distributed Harbor dataset to `<PATH_TO_HARBOR_DATASET>` (default location: `./harbor_dataset/`). Each task follows the standard Harbor layout:

```text
<DATASET_ROOT>/<TRANSLATION_PAIR>/<REPOSITORY>/
├─ task.toml                     # Metadata (languages, base_image, has_public_tests, known_dataset_issue)
├─ instruction.md
├─ environment/
│  ├─ Dockerfile
│  ├─ source_project/            # Read-only reference source repository
│  └─ target_project/            # Build configs, run_tests.sh, public tests, optional scaffolds
└─ tests/
   ├─ test.sh                    # Anti-cheat restore and held-out private evaluation script
   ├─ eval_configs/
   └─ private_tests/
```

Tasks flagged with `known_dataset_issue = true` or `has_public_tests = false` in `task.toml` are skipped automatically when `dataset.all_projects` is `true`.

### 5. Build the offline Docker base images

Build the five shared offline images (`repo-trans-base-{python,cpp,java,csharp,rust}:latest`). When building the Rust image, `build_all.sh` dynamically collects stripped `Cargo.toml` and `Cargo.lock` manifests from `<DATASET_ROOT>/Python_to_Rust/` to pre-cache all locked dependencies, then cleans up temporary files automatically.

```bash
# Default: official upstream package sources (recommended for international environments)
bash docker/base/build_all.sh

# Optional: custom dataset path
bash docker/base/build_all.sh --dataset <PATH_TO_HARBOR_DATASET>

# Optional: enable China-mainland mirror acceleration (TUNA APT/PyPI + rsproxy.cn)
bash docker/base/build_all.sh --cn-mirrors
```

### 6. Configure `default.yaml` and `.env`

Copy the templates and fill in local paths and credentials (never commit `.env` or `default.yaml`):

```bash
cp -n default.example.yaml default.yaml
cp -n .env.example .env
```

`default.yaml`:

```yaml
dataset:
  path: /path/to/harbor_dataset
  all_pairs: false
  source_lang: Java
  target_lang: Python
  all_projects: false
  projects:
    - project_name_1
    - project_name_2
output_dir: results
codegraph:
  base_url: http://127.0.0.1:3000
  timeout_seconds: 120
mapping:
  model_path: /path/to/jina-code-embeddings-1.5b
  model_id: jinaai/jina-code-embeddings-1.5b
  model_revision: 39aeb4fb9b60f930934c78ae5d749a46287c248a
  query_prompt: "Find an equivalent code snippet given the following code snippet:
"
  document_prompt: "Candidate code snippet:
"
  max_length: 4096
ablation:
  disable_batching: false
  disable_localization: false
  disable_source_test_bridge: false
```

`.env`:

```dotenv
LLM_ENDPOINT=https://your-provider.example/v1/chat/completions
LLM_MODEL=your-model-name
LLM_API_KEY=your-api-key
LLM_TIMEOUT_SECONDS=120
LLM_MAX_OUTPUT_TOKENS=16384
LLM_TEMPERATURE=0

# Optional sampling parameters (omitted from request payload when unset)
# LLM_TOP_P=0.8
# LLM_PRESENCE_PENALTY=1.5

# Optional (only for endpoints supporting the thinking parameter)
# LLM_THINKING=disabled
```

## Key Hyperparameters

Runtime paths, service URLs, and LLM sampling parameters (`LLM_TEMPERATURE`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_TOP_P`, `LLM_PRESENCE_PENALTY`, `LLM_THINKING`) are configured via `default.yaml` and `.env`. Method-level defaults used across the pipeline are defined as named constants in their respective modules:

| Stage | Parameter | Default | Location | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Batch Planning | `SOFT_SPLIT_MIN_TOTAL_CASES` | `6` | `localization/public_test_plan.py` | Minimum case count to trigger soft-granularity feedback on oversized batches |
| Batch Planning | `SOFT_SPLIT_MAX_BATCH_CASES` | `3` | `localization/public_test_plan.py` | Soft per-batch case bound when a single batch covers ≥50% of all cases |
| Test Mapping | `mapping.max_length` | `4096` | `default.example.yaml` | Token limit (including prompt prefix) per `JinaEmbeddings` encoding chunk |
| Test Mapping | `CHUNK_OVERLAP` | `256` | `localization/mapping_retrieval.py` | Sliding-window token overlap for long code chunks |
| Test Mapping | `SOURCE_TEST_LIMIT` | `3` | `localization/mapping_retrieval.py` | Top-K source tests retrieved by embedding similarity per target test |
| Test Mapping | `SYMBOL_BONUS_LIMIT` | `2` | `localization/mapping_retrieval.py` | Additional candidates appended by normalized symbol-overlap bonus |
| Test Mapping | `DIRECT_BUSINESS_LIMIT` | `5` | `localization/mapping_retrieval.py` | Top-K source business functions retrieved when source-test traversal yields no candidates |
| Test Mapping | `EVIDENCE_LINE_LIMIT` | `3` | `localization/mapping_review.py` | Maximum direct-call evidence lines per candidate during second-stage reconfirmation |
| LLM Protocol | `DEFAULT_FEEDBACK_RETRIES` | `2` | `localization/llm.py` | Maximum format/contract feedback retries per LLM call |
| Translation | `MAX_RESOURCE_TEXT_BYTES` | `16_384` | `translation/batch_contracts.py` | Maximum byte size for non-source UTF-8 test resource files included in batch context |
| Verification | `MAX_REPAIR_ROUNDS` | `2` | `translation/main.py` | Maximum compile/runtime diagnostic repair rounds per batch |
| Verification | `MAX_DIAGNOSTICS` / `CONTEXT_RADIUS` / `MAX_CONTEXT_SNIPPETS` | `40` / `2` / `10` | `translation/diagnostics.py` | Cap on extracted diagnostic lines, `line±2` snippet radius, and attached source snippets |
| Final Evaluation | `timeout_seconds` | `300` | `translation/harbor_verifier.py` | Offline Harbor private-test verification timeout (seconds) |

## Usage

### Run the end-to-end translation pipeline

```bash
# Default run using default.yaml and .env
.venv/bin/python -m translation.main

# Run embeddings on CPU (recommended when a local LLM server occupies GPU memory)
CUDA_VISIBLE_DEVICES="" .venv/bin/python -m translation.main

# Override config path or language pair via CLI flags
CUDA_VISIBLE_DEVICES="" .venv/bin/python -m translation.main   --config default.yaml --source_lang Python --target_lang Rust
```

Optional `ablation` switches (`disable_batching`, `disable_localization`, `disable_source_test_bridge`) default to `false` and disable batching/assembly (A1), mapping/slicing (A2), or the source-test call-graph bridge (A3) respectively.

Set `dataset.all_pairs: true` to serially run all supported translation pairs under `dataset.path` (ignoring `source_lang`, `target_lang`, `all_projects`, and `projects`) and write an aggregate report to `results/<LLM_MODEL>/logs/all_pairs_summary.json`. Passing `--source_lang` and `--target_lang` overrides `all_pairs` to run only that pair.

Existing workspaces under `results/<LLM_MODEL>/workspace/<PAIR>/<REPO>/` are skipped automatically; remove or archive a task workspace before re-running it.

Final private-test evaluation executes automatically inside `run_repository` once all batches pass public tests. To invoke the verifier programmatically on an existing translation directory, call `translation.harbor_verifier.run_harbor_verifier(task, translated_target, logs_dir, business_files=...)`.

### Programmatic usage of `Localization`

```python
from localization import Localization
from localization.config import load_config

locator = Localization(load_config())

# 1. Plan incremental batches
batches = locator.plan_tests("Java_to_Python", "sample")

# 2. Assemble cumulative public-test rounds
rounds = locator.assemble_tests(
    batches,
    ["<DATASET_ROOT>/Java_to_Python/sample/environment/target_project/public_test"],
    output_dir="/tmp/assembled_sample",
)

# 3. Map batch 1 public tests to source-language entries
mapping_result = locator.map_tests("sample", {1: batches[1]})

# 4. Extract source implementation and dependencies
source_bundle = locator.extract_source(
    "sample",
    [{"filePath": "src/Service.java", "name": "run", "startLine": 10}],
)
```

### Run unit tests

The test suite automatically starts an isolated `codegraph_api` instance on an ephemeral port via `localization/tests/conftest.py` (no manually running server on port 3000 is required). Ensure Node.js `24.x` is on `PATH` and `npm ci` has been run inside `codegraph_api/` (override the service location with `CODEGRAPH_API_DIR` if needed):

```bash
.venv/bin/python -m pytest localization/tests -q
```

## Output Layout

All outputs for a model are written under `<output_dir>/<LLM_MODEL>/`:

- `workspace/<PAIR>/<REPO>/source_project/`: Isolated copy of the reference source repository
- `workspace/<PAIR>/<REPO>/input/target_project/`: Original target build config and public tests
- `workspace/<PAIR>/<REPO>/target_project/`: Latest target translation that passed all cumulative public tests
- `logs/all_pairs_summary.json`: Cross-pair aggregate summary (when `dataset.all_pairs: true`) with pass/fail/skip/private-pass counts and total `metrics`
- `logs/<PAIR>/run_summary.json`: Pair-level summary listing passed, failed, skipped tasks, final `reward`, and aggregated `metrics`
- `logs/<PAIR>/<REPO>/run.log`: Unified formatted log (`translation.*` and `localization.*` INFO records) for the repository run
- `logs/<PAIR>/<REPO>/summary.json`: Repository status, per-batch outcomes, Harbor verification result, and structured `metrics` (`elapsed_seconds`, `llm` calls/tokens/latency by stage, `repair_rounds`)
- `logs/<PAIR>/<REPO>/plan.json`: Full batch plan returned by `plan_tests`
- `logs/<PAIR>/<REPO>/assembly/round_NNN/target_project/`: Materialized cumulative public tests per round
- `logs/<PAIR>/<REPO>/batch_NNN/`: Per-batch `assembly.json`, `mapping.json`, `source_ranges.json`, LLM request/response logs, compiler/test logs, and batch `summary.json` (including per-batch `metrics`)
- `logs/<PAIR>/<REPO>/harbor_verifier/`: Offline private-test artifacts (`verifier/reward.txt`, `reward.json`, `report.json`, `effective_fix.patch`, `public_test_output.log`, `private_test_output.log`)
