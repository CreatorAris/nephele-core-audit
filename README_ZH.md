<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/CreatorAris/CreatorAris/dist/github-snake-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/CreatorAris/CreatorAris/dist/github-snake.svg" />
  <img alt="github contribution snake animation" src="https://raw.githubusercontent.com/CreatorAris/CreatorAris/dist/github-snake.svg" />
</picture>

# Nephele Core Audit

[Nephele Workshop](https://nephele.arisfusion.com) 客户端的可审计子集 —— 数字存证、隐水印、AI 元数据检测。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python](https://img.shields.io/badge/Python-3.10-blue.svg)](https://www.python.org)
[![Tracks](https://img.shields.io/badge/tracks-v0.8.1--beta-purple.svg)](https://nephele.arisfusion.com/changelog)
[![GitHub stars](https://img.shields.io/github/stars/CreatorAris/nephele-core-audit.svg)](https://github.com/CreatorAris/nephele-core-audit/stargazers)
[![GitHub last commit](https://img.shields.io/github/last-commit/CreatorAris/nephele-core-audit.svg)](https://github.com/CreatorAris/nephele-core-audit/commits)

[English](README.md) · [审计白皮书](https://nephele.arisfusion.com/docs/security/audit)

</div>

## 当前快照

目标版本：**0.8.1-beta（尚未发布）**。本快照包含该版本计划发布的版权加固，不能视为 0.8.0-beta.1 安装包已包含这些改动。

来源代码修订为 `a8f54c25ccb55625735187b7a8ccff340df0ed05`。逐文件映射与 SHA-256 见 [SNAPSHOT.json](SNAPSHOT.json)。实际发版后再更新发布状态和对应 tag。

## 这是什么

本仓库镜像了 [Nephele Workshop](https://nephele.arisfusion.com) 桌面客户端中安全相关的 Python 模块，包括数字存证、隐水印、AI 元数据检测三块核心代码。开源此仓库的目的是让任何人 —— 安全研究者、律师、其他画师 —— 都能直接阅读并复现客户端实际运行的代码，而不必反编译已打包的 Windows 构建。

公开的 [技术审计文档](https://nephele.arisfusion.com/docs/security/audit) 在构建期从本仓库读取源码渲染，并锁定到一个固定 commit。文档里每一段代码块都带 "GitHub" 链接，指向本仓库该 commit 下的精确行号区间。

## 范围

包含审计文档引用的模块、安全相关辅助模块和对应回归测试。

| 模块 | 文件 | 职责 |
|:---|:---|:---|
| 数字存证 | `rights/logic.py`、`rights/utils.py`、`rights/tsa_client.py`、`rights/rights_packer.py`、`rights/url_evidence.py`、`rights/certification_manifest.py`、`rights/tsa_verify.py`、`rights/pdf_generator.py` | SHA-256 哈希、Merkle Tree、RFC 3161 TSA 客户端、`.nep` 容器、URL 取证 |
| 浏览器抓取 | `browser/session.py` | URL 取证用到的 Playwright 会话与截图辅助 |
| 隐水印 | `packer/watermark_protection.py`、`packer/logic.py`、`packer/agent_api.py`、`packer/watermark_keys.py`、`workers/watermark_worker.py`、`workers/packer_worker.py` | 认证隐水印、旧格式提取、加密密钥备份恢复、最终文件回读验证 |
| AI 元数据检测 | `validator/logic.py`、`validator/c2pa_verifier.py`、`workers/ai_detector_worker.py` | EXIF / XMP / C2PA 解析、规则匹配、证据分级 |

不在本仓库范围内（各自有独立威胁模型，不公开）：

- 认证、JWT、CAPTCHA（`core/auth/`）
- 许可证与支付（`core/license_manager.py`、`core/payment.py`）
- AI Agent 循环与云端推理（`core/agent_loop.py`、服务端代码）
- 客户端更新与 SSL 固定（`core/updater.py`、`core/ssl_pinning.py`）

## 本次安全边界

- 新水印包含随机作品标识、短署名和 HMAC 校验；旧水印文本仍可读取，但不表示已通过认证。密钥备份加密，恢复会合并现有密钥。
- 新版存证对完整清单摘要申请 RFC 3161 时间戳，将作者声明、作品哈希和可用的水印记录一起绑定。旧包只能证明原本覆盖的文件数据，不能补出旧时刻的署名绑定。
- TSA 令牌验证包含 CMS 签名和到本地受信根的证书链；公开证书位于 `resources/tsa_trust.pem`。
- 水印认证不证明原创或作者身份，也不保证缩放、裁切后仍可提取。
- `tests/unit/` 与 `tests/fixtures/tsa/` 保留原测试路径，含合成测试数据和公开 TSA 令牌；它们供审计阅读，并非独立测试包。

## 版本对应

本仓库的每个 tag 对应一个 Nephele Workshop 客户端发布版本。网站上的审计文档锁定到某个具体 commit / tag，构建期从本仓库读取源码。

目录结构与上游客户端代码树的映射关系：

```
rights/      <-  tools/rights/      （客户端代码树）
packer/      <-  tools/packer/      （客户端代码树）
validator/   <-  tools/validator/   （客户端代码树）
browser/     <-  core/browser/      （客户端代码树）
workers/     <-  core/workers/      （客户端代码树）
```

## 如何阅读本仓库代码

本仓库不是可独立运行的 Python 包。文件保留了原始的 import 路径（例如 `from .utils import ...`），如果不重写路径，单独 import 是无法运行的。本仓库的目的是供阅读，而不是供运行。

如果你需要带注释的逐节解读 —— 每个函数的职责、面对的威胁模型、已知限制 —— 请阅读 [技术审计文档](https://nephele.arisfusion.com/docs/security/audit)。文档按章节引用本仓库，并附有安全分析。

## 本仓库不是

- 不保证与发布的二进制文件逐字节一致。Nuitka 打包的 Windows 二进制可复现构建是另一个独立的难题，本仓库不解决该问题。
- 不是完整客户端代码，只是审计相关子集。
- 不是上游开发主线。补丁先合并到客户端主仓库，每次客户端打 tag 后再同步到本仓库。

## 反馈

审计发现、密码学问题、实现 bug：

- 在本仓库提 issue，或
- 发邮件到 [官网](https://nephele.arisfusion.com) 上列出的安全联系地址

**本仓库不接受 PR。** 它是一个单向下游镜像，桌面客户端是闭源的，任何在这里合并的修改都会在下次同步时被覆盖。请通过 issue 描述你的修复思路；如果我采纳，会落到闭源客户端中，并随下一次打 tag 同步到这里。

## License

MIT，见 [LICENSE](LICENSE)。可自由复制、修改、再分发；保留版权声明即可。

## 相关仓库

- [nephele-verify](https://github.com/CreatorAris/nephele-verify) —— `.nep` 存证文件的独立验证页
- [nephele-wisp](https://github.com/CreatorAris/nephele-wisp) —— 浏览器侧伴侣（Chrome / Edge 扩展）

- [nephele-remote](https://github.com/CreatorAris/nephele-remote) —— 移动端伴侣（Expo / React Native）
