# MistHub Registry — Pure-Rust macOS App Store Catalog

[MistHub](https://qulangya.com) 的公开软件注册表仓库：**只收录纯 Rust 原生打造的 macOS 必备工具**（零 Electron / 零 WebView），支持 `.zip` 与 `.dmg` 校验安装、Ed25519 签名热更新与精确残留卸载。

## 如何上架你的 Rust macOS 应用

### 方式一：在 MistHub 客户端内一键生成并提交（推荐）
打开 **MistHub → 开发者上架**，填写应用名称、仓库、分类、Bundle ID 与安装包链接，即可实时生成标准 JSON 清单，并一键预填跳往本仓库的 [上架申请表单](https://github.com/MistRipple/misthub-registry/issues/new?template=submit-rust-app.yml)。

### 方式二：直接提交 Pull Request
1. 复制 [`apps/_template.json`](./apps/_template.json) 为 `apps/<your-app-id>.json` 并填写真实信息。
2. 支持两种安装校验模式：
   - **`ed25519-manifest`**（推荐）：发布带 Ed25519 签名的 `latest.json`，MistHub 自动验签、支持自动检测未来所有新版本。
   - **`verified-archive`**：直接提供官方 `.zip` 或 `.dmg` HTTPS 下载链接与 64 位 SHA-256 摘要，MistHub 会校验 SHA-256、静默挂载/解压、核验 `CFBundleIdentifier` 与代码签名后原子安装到 `/Applications/`。
3. 运行校验脚本：
   ```bash
   python3 scripts/build_registry.py --check
   ```
4. 发起 Pull Request，CI 自动校验并在合并 `main` 后自动更新根目录 [`registry.json`](./registry.json)，全网 MistHub 客户端刷新即可立即看到并一键安装你的应用！

## 收录标准
- **纯 Rust 原生**：核心代码使用 Rust 原生构建（如 `objc2` / AppKit / GPUI / Metal / CoreAnimation），不收录 Electron / WebView 套壳。
- **macOS 13+ 安全校验**：提供 HTTPS 官方发布源（`.zip` 或 `.dmg`），具备有效代码签名，无恶意收集或隐蔽遥测。
- **透明残留白名单**：可选提供精确的 `Library/...` 残留路径，方便用户在 MistHub 中使用双选项安全卸载。
