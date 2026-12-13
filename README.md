# MistHub Registry — Pure-Rust macOS App Store Catalog

[MistHub](https://qulangya.com) 的公开软件注册表仓库：**只收录纯 Rust 原生打造的 macOS 必备工具**（零 Electron / 零 WebView），支持 `.zip` 与 `.dmg` 校验安装、自动版本追踪与双选项精确残留卸载。

## 上架一次，发版零维护（3 种更新模式）

1. **`github-releases`（推荐，社区开发者零改动）**
   - 只需填写 `githubRepo`（如 `owner/repo`）和发布资产匹配正则 `assetRegex`（匹配 `.dmg` 或 `.zip`）。
   - 本仓库的定时机器人（[`sync-releases.yml`](./.github/workflows/sync-releases.yml)）每 **6 小时** 自动巡检你的最新 GitHub Release、在云端计算真实 `sha256` 和 `sizeBytes` 并更新 `registry.json`。**以后你发任何新版本，都无需再来提 PR 或手动填哈希！**
2. **`ed25519-manifest`（推荐给独立发版应用，实时最高安全）**
   - 发布带 Ed25519 签名的 `latest.json`，MistHub 客户端直连实时验签，发版秒级生效。
3. **`verified-archive`（固定安装包直链）**
   - 适用于非 GitHub Releases 的独立 HTTPS `.zip` / `.dmg` + SHA-256。

## 防重复上架与安全审核机制

- **5 维唯一性硬拦截**：CI 自动禁止重复的 `id`、大小写不敏感 `bundleId`、归一化 `repoUrl`、`appBundleName`（避免 `/Applications/*.app` 冲突）与 `name`。
- **防篡改保护**：PR 若修改已有应用清单，CI 自动发出所有权核验警告，防止非作者恶意劫持下载地址。
- **沙盒残留边界**：`residualPaths` 严格限制在 `Library/` 内且禁止 `..` 路径穿越。

## 如何提交上架

1. **在 MistHub 客户端内提交（推荐）**：打开 **MistHub → 开发者上架**，填写基本信息（内置提交前实时查重），一键预填跳往 [上架申请表单](https://github.com/MistRipple/misthub-registry/issues/new?template=submit-rust-app.yml) 或 PR 创建页。
2. **直接提交 Pull Request**：复制 [`apps/_template.json`](./apps/_template.json) 为 `apps/<id>.json`，运行 `python3 scripts/build_registry.py --check` 后提交 PR。

## Universal 2 与发布校验

官方应用使用 Ed25519 公钥和签名清单，签名内容包括最低系统、CPU 架构、版本、Build、归档地址、长度与 SHA-256。先确认对应版本已发布，再发布注册表。社区应用可提交单架构或双架构归档。解析 GitHub 资产时会排除明确不匹配的架构，并在应用标识、架构或选取规则变化时放弃旧缓存。只有上传记录 ID、版本、地址和体积都一致时才复用该归档摘要。重新上传同名文件会触发重新计算。

构建工具支持 Python 3.9 及以上版本。在仓库根目录执行 `python3 scripts/test_registry.py` 和 `python3 scripts/build_registry.py --check`。
