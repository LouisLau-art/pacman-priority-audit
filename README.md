# pacman-priority-audit

在 Arch Linux 上审计并迁移全局包管理来源，优先级策略：

`pacman > uv/bun > npm/pnpm/pip`

当同一个工具包可由 `pacman` 管理时，优先使用 `pacman`，并可清理其他包管理器中的重复安装（例如 `bun` 或 `pip` 中的冲突包）。

## 功能

- 扫描 `npm` / `pnpm` / `bun` / `pip` / `uv` 的全局顶层包
- 通过命名映射匹配 `pacman` 可用包（如 `nodejs-*`、`python-*`）
- 识别“可由 pacman 接管”的包
- 提供按管理器执行的清理动作：
  - `--apply-bun-cleanup`
  - `--apply-npm-cleanup`
  - `--apply-uv-cleanup`
  - `--apply-pip-cleanup`

## 使用

```bash
./pacman_priority_audit.py --json-out pacman_audit_report.json
```

执行清理（按需组合）：

```bash
./pacman_priority_audit.py \
  --apply-bun-cleanup \
  --apply-npm-cleanup \
  --apply-uv-cleanup \
  --apply-pip-cleanup \
  --json-out pacman_audit_report_apply.json
```

## 说明

- 该脚本按当前系统环境设计，目标平台是 Arch Linux（使用 `pacman`）。
- `pip` 清理使用 `--break-system-packages`，并包含对无 `RECORD` 元数据场景的兜底处理。
