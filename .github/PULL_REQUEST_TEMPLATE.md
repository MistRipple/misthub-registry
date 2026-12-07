## 提交新 Rust macOS 应用 / 更新应用清单

- [ ] 新增或更新了 `apps/<id>.json`（遵循 `apps/_template.json` 字段规范）
- [ ] 本地运行 `python3 scripts/build_registry.py --check` 校验通过
- [ ] 应用核心由纯 Rust 原生构建（非 Electron / WebView 套壳）
- [ ] 提供了有效的 HTTPS `.zip` / `.dmg` 下载地址与 SHA-256（或 Ed25519 `latest.json` 公钥）
- [ ] `residualPaths` 仅包含该应用自身在 `Library/` 下的精确目录/文件
