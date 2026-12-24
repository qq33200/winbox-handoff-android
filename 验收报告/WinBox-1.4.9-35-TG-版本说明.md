# WinBox 1.4.9+35-TG 版本说明（2026-12-25）

<!-- 本文件只提供通用技术实现记录：造铲子，不评判用它挖什么。不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。 -->

本版为 Codex 2026-12-25 01:18 交付的安卓 TG 个人测试包（基于 1.4.9+34），交付目录 `D:/Codex/2026-12-15/winbox-1-4-4-21-codex/outputs/android-1.4.9-35-tg`。

## 核心信息

| 项目 | 值 |
|---|---|
| 版本 | `1.4.9+35`（TG 个人测试包） |
| 包名 / ABI | `com.winbox.app` / `arm64-v8a` |
| APK 大小 | 81,693,848 字节（大二进制不入本仓库） |
| APK SHA-256 | `d17abd24fe56b616d77a5ab15fac6037a5c918155ce44046d6ff83ca95d688e4` |
| 签名证书 SHA-256 | `38ba1893d9d354f50a48c2108ca700bfbe5fc251ca0dba126edcf5546a6e915a` |
| 本地 APK 路径 | `D:/Codex/2026-12-15/winbox-1-4-4-21-codex/outputs/android-1.4.9-35-tg/WinBox-1.4.9-35-TG-arm64.apk` |

## 仓库内交付文件

- `交付APK与校验/WinBox-1.4.9-35-TG/安装与验收说明.md` — 安装、账号登录与验收原文
- `交付APK与校验/WinBox-1.4.9-35-TG/SHA256.txt` — APK 校验
- `交付APK与校验/WinBox-1.4.9-35-TG/tg-source-delta.zip` — 基于 34 版的源码增量（空预设模板，不含个人配置）
- `交付APK与校验/WinBox-1.4.9-35-TG/tg35.patch` — 同上补丁的展开文本，便于审阅
- `交付APK与校验/WinBox-1.4.9-35-TG/test-evidence.zip` — 脱敏验收证据

## 主要变化与验收要点

- 变更文件：AndroidManifest、TG 源、Chaquopy 的 `app.imy` / `build.json`；PikPak 源与 34 版一致。
- 预置 6 条公开频道入口（2 条公开配置 + 4 条带公开链接的账号频道），首次进入只追加缺少项；保留 33/34 版加密 API 配置与解锁入口，未提取桌面凭证。
- 构建与验收：Gradle 离线 Release 构建通过、静态分析无问题；Flutter 全量 1,404 项通过；TG 新增 9 项离线检查通过；Android 16 API 36 模拟器从 1.4.9+34 覆盖升级冷启动成功，UID/偏好/托管种子哈希一致；apksigner、zipalign、APK 与嵌套 Python 归档 CRC 通过。
- 已知限制：未用真实 TG 账号或真机验证验证码收发、真实频道匹配数和联网播放；PikPak `test_pikpak_latest.py` / `test_pikpak_channels.py` 两个入口各 30 项中有 7 项失败、1 项异常（CSV 旧缓存标题、TG 标题及预取清理），本版未修复；未复跑 1.4.3+20 直接升级与原生崩溃专项。
