# 参与贡献

感谢你愿意改进 IcoGenerator。提交前请阅读本指南与 [SECURITY.md](SECURITY.md)。

## 开发环境

要求 Python 3.10+：

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS / Linux

python -m pip install -e ".[dnd]"
```

只做 CLI / Web 开发时可省略 `[dnd]`。SVG 测试需要可选依赖 `cairosvg` 和系统 Cairo。

## 本地回归

项目不单独维护 `tests/` 目录，跨平台回归脚本由 CI 与本地共用：

```bash
python scripts/run_regressions.py
python -m compileall -q src packaging
icogen doctor
icogen convert examples/logo.png --dry-run -s 16,32,48,256
icogen compose examples/icon-sources -s 16,32,48 --dry-run
```

桌面 GUI 回归在 Windows / macOS CI 中执行；无图形环境的 Linux 只做编译和核心逻辑验证。

## 版本与文档

版本号只维护在两处：

- `pyproject.toml` → `version`
- `src/icogenerator/__init__.py` → `__version__`

README 不写具体版本号。功能变更需同步：

- `CHANGELOG.md`（只追加）
- 相关 `docs/` 文档
- `scripts/run_regressions.py` 或 CI 中的对应回归

## PR 检查清单

- [ ] 正常、边界和异常路径均有覆盖。
- [ ] 未引入新的运行时依赖；可选依赖未安装时可降级。
- [ ] 未提交密钥、令牌、用户图片、配置、日志或生成产物。
- [ ] README 示例可在全新环境复现。
- [ ] 版本号两处一致，CHANGELOG 已追加。
- [ ] 提交信息只描述变更本身，不含自动化工具或维护轮次字样。

## 发布

发布由维护者执行：测试机验收 → 提交推送 → CI 全矩阵通过 → 创建 `vX.Y.Z` Tag → Release 工作流构建与清理。不要移动已发布 Tag。
