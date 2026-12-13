# IcoGenerator

**一张源图，生成网站、Windows 与 PWA 所需的全部图标。**

离线运行、输出可复现，桌面 / Web / 管理台 / CLI 共用同一套 Pillow 核心。

[![CI](https://github.com/chinayury/IcoGenerator/actions/workflows/ci.yml/badge.svg)](https://github.com/chinayury/IcoGenerator/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/chinayury/IcoGenerator?include_prereleases)](https://github.com/chinayury/IcoGenerator/releases)
[![License](https://img.shields.io/github/license/chinayury/IcoGenerator)](LICENSE)
[![Python](https://img.shields.io/badge/python-%3E%3D3.10-blue)](https://www.python.org/)

**[下载 Releases](https://github.com/chinayury/IcoGenerator/releases)** · **[快速开始](#快速开始)** · **[查看界面预览](#界面预览)** · **[English positioning](#english)**

![IcoGenerator Hero](docs/assets/readme-hero.png)

## 选择你的入口

| 用户任务 | 推荐入口 | 推荐能力 |
|---|---|---|
| 给网站加 favicon | 网页版 / 桌面版 | favicon 预设、站点物料包 |
| 制作 Windows 应用图标 | 桌面版 / CLI | windows 预设、多尺寸 ICO |
| 制作 PWA / Android 图标 | 网页版 / CLI | maskable、android-chrome、manifest |
| 精修像素画小图标 | CLI | `compose` 精确尺寸合成 |
| 批量处理或 CI | CLI | 递归转换、`--dry-run`、失败隔离 |
| 隐私敏感或离线环境 | 桌面版 / CLI | 本地优先、图片不上传 |

| 形态 | 启动方式 | 适用场景 |
|---|---|---|
| 桌面版 GUI | `icogen desktop` | 单机日常使用，支持拖拽 |
| 本地网页版 | `icogen serve` 后访问 `/app` | 浏览器操作、批量处理 |
| 管理控制台 | `icogen serve` 后访问 `/admin` | 管理员配置对象存储、查看产物 |
| 命令行 | `icogen convert` | 服务器、脚本、CI 流水线 |

## 核心能力

### 生成与适配

- 一次生成多尺寸 ICO：16 / 24 / 32 / 48 / 64 / 128 / 256 任意组合。
- 精确尺寸源图合成：`icogen compose` 将设计师分别优化的 PNG 原样打包，不缩放、不裁切、不补边。
- 非正方形图片不变形：cover / contain / maskable / stretch 四种策略。
- 透明边框裁切、内容留白、安全区比例与补边颜色均可调。
- BMP / PNG 帧可选，并给出浅色 / 深色标签页可见性提示。

### 站点物料与自动化

- full / minimal 两档站点物料包：ICO、PNG、manifest、HTML 片段、磁贴与自说明清单。
- SVG 源图可透传 `favicon.svg`，支持合并既有 `manifest.json`。
- 桌面批量、CLI 递归、动图选帧、独立 PNG 与确定性 ZIP。
- 运行时就绪依赖只有 Pillow；S3 签名使用标准库实现。

### 隐私与部署

- 所有结果先落本地，对象存储由管理员显式启用。
- CLI 与桌面的显式 ICO/ZIP 导出使用原子写入，拒绝覆盖源文件或签名不匹配的已有目标。
- 本地产物与元数据同生同灭：登记失败自动回滚文件，索引读写失败不会被当成空数据而覆盖已有记录。
- 回环监听保持免生成令牌；非回环监听自动启用独立生成令牌、限流、并发和存储配额。
- Docker / wheel / sdist / Windows / Linux 发布产物由 CI 自动生成。

## 快速开始

### 下载即用

不想安装 Python？直接前往 [Releases](https://github.com/chinayury/IcoGenerator/releases)：

- Windows：桌面 EXE + `icogen.exe`
- Linux：`icogen` 可执行文件
- Docker：`ghcr.io/chinayury/icogenerator:latest`

### 源码安装

要求 Python 3.10+：

```bash
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

python -m pip install ".[dnd]"
icogen desktop
```

只使用 CLI 或 Web：

```bash
python -m pip install .
icogen --version
icogen doctor
icogen serve
```

`python -m icogenerator` 需要在安装项目之后使用；`requirements.txt` 只用于依赖环境复现，不是项目安装命令。

SVG 输入需要可选依赖 `cairosvg` 和系统 Cairo；桌面现代主题需要可选依赖 `ttkthemes`。

## 可运行示例

仓库自带 [examples/](examples/README.md)，无需准备额外图片：

```bash
icogen convert examples/logo.png --dry-run -s 16,32,48,256
icogen convert examples/wide.png --fit contain --pad-opaque -s 16,32,48
icogen convert examples/logo.png --site-assets --site-assets-set minimal -o ./out
icogen compose examples/icon-sources -s 16,32,48 --dry-run
```

预期产物包括：

```text
out/
├── logo.ico
├── logo-16x16.png
├── logo-32x32.png
└── site-assets.zip
```

完整参数见 [功能使用说明](docs/03-功能使用说明.md)。

## 界面预览

![网页版界面](docs/assets/web-ui.png)

![生成与下载演示](docs/assets/readme-demo.gif)

网页版预览直接使用服务端从生成 ICO 解码出的真实帧，不再用源图重新模拟裁切。

## 远程部署与安全

默认仅监听 `127.0.0.1`。监听 `0.0.0.0`、`::` 或局域网地址时，生成接口需要独立 Bearer 令牌：

```bash
icogen serve --host 0.0.0.0
# 启动日志会分别打印管理员令牌与生成令牌
```

也可以通过环境变量固定生成令牌：

```bash
export ICOGEN_API_TOKEN="replace-with-a-long-random-token"
```

默认保护：

- 每个 IP 30 次/分钟；
- 最多 2 个并发生成任务；
- 最多 5000 个本地产物；
- 本地存储最多 1 GiB。

可通过配置文件 `security` section 或以下环境变量调整：

```text
ICOGEN_RATE_LIMIT_PER_MINUTE
ICOGEN_MAX_CONCURRENT_GENERATIONS
ICOGEN_MAX_ARTIFACTS
ICOGEN_MAX_STORAGE_BYTES
```

管理接口始终使用独立管理员令牌。详见 [部署教程](docs/02-环境部署教程.md) 与 [安全设计](docs/04-安全设计说明.md)。

## 文档与社区

| 文档 | 内容 |
|---|---|
| [项目介绍与架构](docs/01-项目介绍与架构.md) | 模块结构、分层原则、技术选型 |
| [环境部署教程](docs/02-环境部署教程.md) | 安装、配置、启动、对象存储接入 |
| [功能使用说明](docs/03-功能使用说明.md) | 桌面版 / 网页版 / 管理台 / CLI 用法 |
| [安全设计说明](docs/04-安全设计说明.md) | 鉴权、CSRF、路径防护、凭据管理 |
| [开发日志](docs/05-开发日志.md) | 缺陷修复、功能新增、版本迭代 |
| [同类项目调研](docs/06-同类项目调研与借鉴要点.md) | 调研、筛选与借鉴取舍 |
| [Roadmap](ROADMAP.md) | 候选方向与明确不做事项 |
| [FAQ](FAQ.md) | 安装、SVG、PATH、兼容性等常见问题 |
| [参与贡献](CONTRIBUTING.md) | 开发环境、回归命令与 PR 清单 |
| [安全报告](SECURITY.md) | 私密漏洞报告流程 |
| [更新日志](CHANGELOG.md) | 版本变更记录 |

如果 IcoGenerator 帮你节省了时间，欢迎 Star；也欢迎提交 Bug、使用场景和改进建议。

## English

**IcoGenerator** is an offline-first, reproducible ICO, favicon and PWA asset generator for Windows, desktop, web and CI workflows. It ships a Tkinter desktop app, a local web UI, an admin console and a CLI, all sharing one Pillow-based core.

## CI 与发布产物

| 产物 | 内容 |
|---|---|
| Python 包 | wheel + sdist；安装后提供 `icogen` / `icogen-desktop` |
| Windows 包 | 桌面版 EXE + `icogen.exe`、第三方许可与校验和 |
| Linux 包 | `icogen` 可执行文件、第三方许可与校验和 |
| Docker 镜像 | `ghcr.io/chinayury/icogenerator:<version>`、`:latest` |

Windows 可执行文件未签名，首次运行可能触发 SmartScreen 提示。

## 许可与信息

开发者：智维ITMSKY
版权：Copyright (C) 2026 智维ITMSKY
官网：http://www.itmsky.com
许可证：GNU Affero General Public License v3.0 or later（AGPL-3.0-or-later，见 LICENSE）
SPDX-License-Identifier: AGPL-3.0-or-later

> 本程序是自由软件：你可以遵照 GNU Affero 通用公共许可证第3版或后续版本的规定，重新分发和/或修改它。
> 本程序旨在广泛共享，但不提供任何担保；甚至不包含适销性和特定用途适用性的默示保证。详情请参阅 GNU Affero General Public License。
> 如果你修改本程序并通过网络向公众提供服务（SaaS、Web、API等在线服务），你必须向该服务的使用者提供对应修改后的完整源代码。
> 你应当随本程序一同收到 GNU Affero General Public License 的副本；如未收到，详见 https://www.gnu.org/licenses/。
