# WinBox 1.4.6+23 全量回归与 APK 验收报告

## APK

| 项目 | 结果 |
|---|---|
| 包名 / 版本 | com.winbox.app 1.4.6+23 |
| ABI | arm64-v8a |
| 大小 | 79,086,539 字节 |
| SHA-256 | 6db645369d0d2bcec774c7df42c83758d226ae42a6eb19641e7df7d458a96793 |
| 正式证书 SHA-256 | 38ba1893d9d354f50a48c2108ca700bfbe5fc251ca0dba126edcf5546a6e915a |
| APK v2 签名、16 KB 对齐、ZIP 完整性 | 通过 |
| ARM64 原生库 | 22 个 |
| 请求权限集合 | 与 1.4.5+22 相同 |

## 测试

- PikPak 频道与 CSV 标题专项 30 项通过。
- 38 条带网络延迟的合成分享链接，CSV 标题与逐条粘贴结果一致。
- 多条粘贴和单条粘贴使用相同标题解析器。单条失败时其余条目名称仍正常显示。
- file_name 字段测试覆盖 CSV 列表和分享详情页标题回退。
- 相同 CSV 重新导入保留原名称与子目录信息。
- 表格导入专项通过，Python 编译检查通过。
- Flutter 全量回归完成 1552 项，可见测试通过 1398 项，失败 0，错误 0。
- Flutter 静态分析通过，结果为 No issues found。
- Release Gradle 构建成功，构建前后 644 项源码文件快照一致。

## 安装与设备验收边界

在独立 Android 16 AVD WinBox146 上，从签名版 1.4.5+22 使用 adb install -r 覆盖升级到 1.4.6+23。升级前后 FlutterSharedPreferences.xml 的 SHA-256 一致。应用 files/imported-torrents/real_baseline.torrent 的 SHA-256 和 903,392 字节长度保持一致。升级后 MainActivity 正常显示。该 AVD 处于首次同意使用协议前的状态，画面停在协议页，没有替用户点击同意。AVD 为 x86_64 主系统并带 arm64 翻译层，网络接口已离线隔离。

没有安装到 vivo V2415A 真机。PikPak 测试使用本地合成 HTTP 响应，没有连接实时 PikPak 服务。自动化结果不能替代真机网络验收。
