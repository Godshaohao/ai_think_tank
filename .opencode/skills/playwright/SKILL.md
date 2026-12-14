---
name: playwright
description: "Use when the task requires automating a real browser from the terminal (navigation, form filling, snapshots, screenshots, data extraction, UI-flow debugging) via `playwright-cli` or the bundled wrapper script."
---


# Playwright CLI Skill

Drive a real browser from the terminal using `playwright-cli`. Use the bundled wrapper with the installed CLI.
Treat this skill as CLI-first automation. Do not pivot to `@playwright/test` unless the user explicitly asks for test files.

## 内网运行条件

使用已批准的本地 `playwright-cli` 和已准备好的浏览器。先核对 CLI 是否可用，随后使用项目内包装脚本。CLI 或浏览器缺失时，记录本次浏览器验证未执行。

Firefox 自动验收需要与当前 CLI 中 Playwright 版本匹配的专用 Firefox 构建。系统自带 Firefox 可用于人工验收。在已有 Node.js 的环境中，可用单独交付的离线 CLI 包或批准的 npm 镜像配置 `playwright-cli`。运行 `playwright-cli install-browser firefox --dry-run` 确认目标平台的浏览器构建与缓存路径，由内网准备对应浏览器和系统库。见 [Playwright Firefox 说明](https://playwright.dev/docs/browsers#firefox)。

```bash
command -v playwright-cli
PWCLI="$PWD/.opencode/skills/playwright/scripts/playwright_cli.sh"
"$PWCLI" --help
```

Firefox 验收示例：`"$PWCLI" open --browser=firefox http://127.0.0.1:8000`。

从其他工作目录执行时，将 `PWCLI` 指向实际 Skill 的绝对路径。示例 URL 使用本地服务，请替换为已获授权的测试页面。

## Core workflow

1. Open the page.
2. Snapshot to get stable element refs.
3. Interact using refs from the latest snapshot.
4. Re-snapshot after navigation or significant DOM changes.
5. Capture artifacts (screenshot, pdf, traces) when useful.

Minimal loop:

```bash
"$PWCLI" open http://127.0.0.1:8000
"$PWCLI" snapshot
"$PWCLI" click e3
"$PWCLI" snapshot
```

## When to snapshot again

Snapshot again after:

- navigation
- clicking elements that change the UI substantially
- opening/closing modals or menus
- tab switches

Refs can go stale. When a command fails due to a missing ref, snapshot again.

## Recommended patterns

### Form fill and submit

```bash
"$PWCLI" open http://127.0.0.1:8000/form
"$PWCLI" snapshot
"$PWCLI" fill e1 "user@example.com"
"$PWCLI" fill e2 "password123"
"$PWCLI" click e3
"$PWCLI" snapshot
```

### Debug a UI flow with traces

```bash
"$PWCLI" open http://127.0.0.1:8000 --headed
"$PWCLI" tracing-start
# ...interactions...
"$PWCLI" tracing-stop
```

### Multi-tab work

```bash
"$PWCLI" tab-new http://127.0.0.1:8000
"$PWCLI" tab-list
"$PWCLI" tab-select 0
"$PWCLI" snapshot
```

## Wrapper script

The wrapper calls the installed CLI and preserves the optional session name:

```bash
"$PWCLI" --help
```

Prefer the wrapper unless the repository already standardizes on a global install.

## References

Open only what you need:

- CLI command reference: `references/cli.md`
- Practical workflows and troubleshooting: `references/workflows.md`

## Guardrails

- Always snapshot before referencing element ids like `e12`.
- Re-snapshot when refs seem stale.
- Prefer explicit commands over `eval` and `run-code` unless needed.
- When you do not have a fresh snapshot, use placeholder refs like `eX` and say why; do not bypass refs with `run-code`.
- Use `--headed` when a visual check will help.
- When capturing artifacts in this repo, use `output/playwright/` and avoid introducing new top-level artifact folders.
- Default to CLI commands and workflows, not Playwright test specs.
