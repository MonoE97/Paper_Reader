# Paper Reader 维护约定

## 工作入口

- [单篇 Skill](paper_reader/SKILL.md) 负责 Zotero 阅读、显式 PDF 入库、分析审查、计划、写入和核验。3.0 使用 Zotero 10 官方本地 API。仅在用户明确要求入库时生成入库计划。独立本地 PDF 分析沿用单独安装的 2.2。
- [批量 Skill](paper_reader_batch/SKILL.md) 通过 CLI 调用 manifest 中明确指定的核心安装，展示全部文献或重复对，只串行执行用户选中的可执行项。分析、schema、模板和写入恢复逻辑由核心维护。
- 安装、公开命令和验收范围见[中文 README](README.zh-CN.md)。公开接口变更时，同步中英文 README、对应 Skill、UI metadata、schema 和版本信息。保留 2.2 源码、测试及历史运行数据，3.0 不自动迁移或回退。

## 操作 Zotero

- 同一时间只在一台机器上执行 Zotero 写入。每次运行前由用户确认本机条目、笔记和 PDF 附件均已同步到最新状态。每台机器只启用一个核心写入安装，使用固定的 `.paper_reader_official/` 协调目录。每次运行读取本机 Server ID，显式选定条目和 PDF；实例变化后重新获取快照和批准。
- **先预览，后批准，再执行。** 逐项展示文献、目标、操作、原因、重复证据和阻断项，笔记须可查阅完整 Markdown 和 HTML。批准绑定计划摘要及所选操作，排除父操作时一并排除依赖项。内容、来源或目标变化后重新确认受影响项。
- 所有库内写入只经核心 [executor.py](paper_reader/src/paper_reader/operations/executor.py)。Zotero 的 Always Allow 仅授予应用访问权。禁止直接写 API、MCP、SQLite、storage 或 Better Notes 配置。凭据不得进入代码、Git、运行产物、日志或对话。
- 写后完整读回。超时、崩溃或回执丢失先用 `plan reconcile` 只读核对。零匹配须另获明确批准才可重试，多匹配须暂停处理。保留 journal 和原操作身份。只有独立核验另一端的条目及相关附件后才可报告远端可见。
- 入库保留源 PDF 的路径、文件名和字节，条目用论文原题名，沿用有效分类并保留已有归属。重复清理须逐对确认保留项、笔记、附件及分类变更，只将获批的重复条目移入 Zotero 回收站。

## 阅读笔记

- 正文用中文，保留原题名、专名、单位和英文标签。结论、方法、贡献及作者明示的局限须有 PDF 原文或图表定位。外部网页仅作有来源的交叉核对。字段与证据要求见[分析合同](paper_reader/references/summary-schema.md)。
- 沿用现有模板，完成 `analysis seal` 后生成计划。每次新建 `[Codex Summary] <原题名> - YYYY-MM-DD` 子笔记，同日重名加版本后缀，保留旧笔记。

## 开发与验证

- 功能开发使用分支或 worktree。规则改动先更新文档，新目录先约定用途、命名和清理方式。设计与计划放在本地 `docs/superpowers/`，测试和审查记录放在 `.superpowers/sdd/`。历史审批和进度写入相应记录。运行数据、凭据、缓存和本地草稿不得提交或打包。
- 删除文件、目录或 Git 历史，修改 `.env`、凭据、CI/CD 或数据库结构，迁移数据，修改系统配置或安装全局依赖，以及 push、rebase、hard reset、创建远端和公开发布，均须事先取得用户针对本次操作的批准。
- 使用 Python ≥3.13 和 uv，在各 Skill 根目录运行命令。仅改根文档时，两个目录各跑 `uv run pytest -q tests/test_default_workflow_docs.py` 和 `uv run python scripts/validate-skill.py .`，再回仓库根目录跑 `git diff --check`。
- 改动运行时或安装合同时，按 README 验证两个独立安装的 `uv sync --locked`、完整 pytest、CLI help/version 和核心 PDF smoke。测试使用合成库。已知 v2 失败如实单列，保留测试。
- 发布验证使用 `scripts/validate-committed-release-bundles.sh <commit> /tmp`，从确切 commit 导出 tracked files，在仓库外全新、非 sibling 目录验证，保留旧安装。离线测试、真实本机写入、跨端观察及发布验证分别报告。
- 修改 `scripts/validate-committed-release-bundles.sh` 或其测试时，从仓库根目录运行 `uv run --project paper_reader pytest scripts/tests/test_validate_committed_release_bundles.py -q` 和 `bash -n scripts/validate-committed-release-bundles.sh`。
